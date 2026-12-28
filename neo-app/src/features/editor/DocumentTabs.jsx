import { useCallback, useEffect, useRef, useState } from 'react';
import { useDialog } from '../../context/DialogContext.jsx';
import { api as apiRaw } from '../../lib/apiClient.js';
import { useFullscreen } from '../../lib/fullscreen.js';
import EditorPage from './EditorPage.jsx';

/**
 * 문서 탭 묶음 (원본 Tiny 의 문서 탭).
 * - 탭 하나 = EditorPage 인스턴스 하나 = PDF 엔진 세션 하나.
 * - 활성 탭만 보이고, 숨은 탭은 상태를 유지한다.
 * - 첫 탭의 키는 '' 이고 엔진 세션은 창 식별자 그대로 쓴다 (기존 동작과 같다).
 * - 탭은 끌어서 순서를 바꿀 수 있다. 키와 문서 세션은 그대로 두고 줄 순서만 바꾼다.
 * - 경로 없는 탭은 '새 문서 N' 으로 구분한다. 번호는 탭이 생길 때 비어 있는 가장 작은 수다.
 * - Ctrl+W 탭 닫기, Ctrl+Tab / Ctrl+Shift+Tab 탭 전환.
 * - 창 닫기 요청은 여기서 수정된 탭을 차례로 확인한 뒤 응답한다.
 */

/** 탭 하나를 대상 탭의 앞이나 뒤로 옮긴다. 같은 자리면 원래 배열을 돌려준다. */
function moveTab(list, fromKey, targetKey, after) {
  const from = list.findIndex((tab) => tab.key === fromKey);
  if (from < 0 || fromKey === targetKey) return list;
  const moving = list[from];
  const without = list.filter((tab) => tab.key !== fromKey);
  let insert = without.findIndex((tab) => tab.key === targetKey);
  if (insert < 0) return list;
  if (after) insert += 1;
  if (insert === from) return list;
  const next = [...without];
  next.splice(insert, 0, moving);
  return next;
}

const SELECTED_TAB =
  'bg-white text-slate-800 before:absolute before:inset-x-0 before:top-0 before:h-[2px] before:rounded-t-md before:bg-app-accent before:content-[\'\']';
const IDLE_TAB = 'bg-slate-100 text-slate-500 hover:bg-slate-200 hover:text-slate-800';

/** document window 로 넘어온 파일(?open=...)을 읽는다. 지우는 것은 마운트 뒤에 한다. */
function readOpenParam() {
  try {
    return new URL(window.location.href).searchParams.get('open') || '';
  } catch {
    return '';
  }
}

/** 파일 > 새 문서로 연 창(?new=1)이면 첫 탭에 빈 문서를 만든다. */
function readNewParam() {
  try {
    return new URL(window.location.href).searchParams.get('new') === '1';
  } catch {
    return false;
  }
}

function clearOpenParam() {
  try {
    const url = new URL(window.location.href);
    if (!url.searchParams.has('open') && !url.searchParams.has('new')) return;
    url.searchParams.delete('open');
    url.searchParams.delete('new');
    window.history.replaceState(null, '', url.toString());
  } catch {
    // URL 을 바꾸지 못해도 열기는 이미 끝났다.
  }
}

let tabSeq = 0;
function newTabKey() {
  tabSeq += 1;
  return `t${tabSeq}`;
}

function sameState(a, b) {
  return (
    Boolean(a) &&
    Boolean(b) &&
    a.name === b.name &&
    a.path === b.path &&
    a.open === b.open &&
    a.modified === b.modified &&
    a.opening === b.opening
  );
}

/** 열린 대화상자가 보이면 탭 단축키를 쓰지 않는다 (대화상자 뒤의 탭이 닫히거나 바뀌지 않게). */
function modalOpen() {
  return [...document.querySelectorAll('[aria-modal="true"]')].some((el) => el.getClientRects().length > 0);
}

export default function DocumentTabs() {
  const dialog = useDialog();
  const [tabs, setTabs] = useState(() => {
    const initialPath = readOpenParam();
    return [{ key: '', initialPath, createNew: !initialPath && readNewParam(), blankNo: 0 }];
  });
  const [activeKey, setActiveKey] = useState('');
  const [states, setStates] = useState(/** @type {Record<string, any>} */ ({}));
  const [dragKey, setDragKey] = useState(/** @type {string | null} */ (null));
  const [dropHint, setDropHint] = useState(/** @type {{ key: string, after: boolean } | null} */ (null));

  // 콜백과 비동기 흐름에서 최신 값을 읽기 위한 참조
  const tabsRef = useRef(tabs);
  tabsRef.current = tabs;
  const activeRef = useRef(activeKey);
  activeRef.current = activeKey;
  const statesRef = useRef(states);
  statesRef.current = states;
  const controlsRef = useRef(/** @type {Map<string, { confirmClose: () => Promise<boolean>, closeDoc: () => void, openPaths: (paths: string[]) => Promise<void> }>} */ (new Map()));
  const tabDragRef = useRef(/** @type {{ key: string, x: number, y: number, moved: boolean } | null} */ (null));
  const dropHintRef = useRef(/** @type {{ key: string, after: boolean } | null} */ (null));
  const htmlDragKeyRef = useRef(/** @type {string | null} */ (null));

  const clearTabDrag = () => {
    tabDragRef.current = null;
    dropHintRef.current = null;
    setDragKey(null);
    setDropHint(null);
  };

  const hintAt = (clientX, clientY, fromKey) => {
    const node = document.elementFromPoint(clientX, clientY);
    const tabEl = node instanceof Element ? node.closest('[data-tab-key]') : null;
    if (!tabEl) return null;
    const key = tabEl.getAttribute('data-tab-key') ?? '';
    if (key === fromKey) return null;
    const rect = tabEl.getBoundingClientRect();
    return { key, after: clientX > rect.left + rect.width / 2 };
  };

  useEffect(() => {
    clearOpenParam();
  }, []);

  const handleDocChange = useCallback((key, next) => {
    setStates((prev) => (sameState(prev[key], next) ? prev : { ...prev, [key]: next }));
  }, []);

  const registerControls = useCallback((key, controls) => {
    if (controls) controlsRef.current.set(key, controls);
    else controlsRef.current.delete(key);
  }, []);

  const focusLocalDocument = useCallback((filePath) => {
    const tab = tabsRef.current.find(({ key }) => statesRef.current[key]?.path === filePath);
    if (!tab) return false;
    setActiveKey(tab.key);
    return true;
  }, []);

  /** 새 탭을 그리기 전에 경로를 예약한다. 동시에 온 열기 요청은 예약된 탭을 찾는다. */
  const openInNewTab = useCallback(async (filePath) => {
    const key = newTabKey();
    const frame = window.frame;
    if (frame?.reserveDocumentOpen && !(await frame.reserveDocumentOpen(key, filePath))) return false;
    setTabs((prev) => [...prev, { key, initialPath: filePath, createNew: false, blankNo: 0 }]);
    setActiveKey(key);
    return true;
  }, []);

  /** 파일 > 새 문서 (새 탭 설정)와 탭 줄의 + 단추: 빈 문서를 만든 탭을 끝에 붙인다. */
  const openBlankTab = useCallback(() => {
    const key = newTabKey();
    setTabs((prev) => [...prev, { key, initialPath: '', createNew: true, blankNo: 0 }]);
    setActiveKey(key);
  }, []);

  // 경로 없는 탭에 '새 문서 N' 번호를 붙이고, 파일이 열린 탭의 번호는 돌려준다.
  useEffect(() => {
    setTabs((prev) => {
      const used = new Set(prev.filter((tab) => tab.blankNo && !states[tab.key]?.path).map((tab) => tab.blankNo));
      let changed = false;
      const next = prev.map((tab) => {
        const info = states[tab.key];
        if (!info) return tab;
        if (info.path) {
          if (!tab.blankNo) return tab;
          changed = true;
          return { ...tab, blankNo: 0 };
        }
        if (tab.blankNo || info.opening) return tab;
        let blankNo = 1;
        while (used.has(blankNo)) blankNo += 1;
        used.add(blankNo);
        changed = true;
        return { ...tab, blankNo };
      });
      return changed ? next : prev;
    });
  }, [states]);

  useEffect(() => window.frame?.onActivateDocumentTab?.((key) => {
    if (tabsRef.current.some((tab) => tab.key === key)) setActiveKey(key);
  }), []);

  const closeTab = useCallback(async (key) => {
    const controls = controlsRef.current.get(key);
    if (!controls) return;
    // 마지막 탭은 닫지 않고 빈 문서로 되돌린다 (원본: 마지막 탭을 닫으면 빈 문서 탭을 다시 만든다).
    if (tabsRef.current.length <= 1) {
      controls.closeDoc();
      return;
    }
    setActiveKey(key);
    const proceed = await controls.confirmClose();
    if (!proceed) return;

    const remaining = tabsRef.current.filter((tab) => tab.key !== key);
    if (!remaining.length) return;
    window.frame?.forgetDocumentTab?.(key);
    setTabs(remaining);
    setStates((prev) => {
      const next = { ...prev };
      delete next[key];
      return next;
    });
    if (activeRef.current === key) setActiveKey(remaining[remaining.length - 1].key);
    // 이 탭의 엔진 프로세스를 끈다. 첫 탭 세션도 같은 방식으로 정리된다.
    void apiRaw('pdf.closeTab', {}, { tab: key }).catch(() => undefined);
  }, []);

  useEffect(() => {
    const onKeyDown = (event) => {
      if (!(event.ctrlKey || event.metaKey) || event.altKey || modalOpen()) return;
      const key = event.key.toLowerCase();
      if (key === 'w' && !event.shiftKey) {
        event.preventDefault();
        // 누르고 있어도 탭을 한 번만 닫는다.
        if (!event.repeat) void closeTab(activeRef.current);
        return;
      }
      if (key !== 'tab') return;
      event.preventDefault();
      const step = event.shiftKey ? -1 : 1;
      const list = tabsRef.current;
      if (list.length < 2) return;
      const index = list.findIndex((tab) => tab.key === activeRef.current);
      setActiveKey(list[(index + step + list.length) % list.length].key);
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [closeTab]);

  // 창 닫기: 수정된 탭을 차례로 확인한다. 하나라도 취소하면 닫기를 막는다.
  useEffect(() => {
    const frame = window.frame;
    if (!frame?.onCloseRequest) return undefined;
    return frame.onCloseRequest(async () => {
      let proceed = true;
      try {
        for (const tab of tabsRef.current) {
          if (!statesRef.current[tab.key]?.modified) continue;
          const controls = controlsRef.current.get(tab.key);
          if (!controls) continue;
          setActiveKey(tab.key);
          proceed = await controls.confirmClose();
          if (!proceed) break;
        }
      } catch {
        // 확인 중 오류가 나도 응답은 반드시 보낸다. 안 보내면 메인 프로세스가 영원히 기다린다.
        proceed = false;
      }
      frame.respondClose(proceed);
    });
  }, []);

  // 인쇄, 탐색기, Finder가 파일을 여러 번 나눠 보내도 수신 순서대로 같은 열기 규칙을 적용한다.
  useEffect(() => {
    const frame = window.frame;
    if (!frame?.onOpenPaths) return undefined;
    let chain = Promise.resolve();
    return frame.onOpenPaths((paths) => {
      chain = chain.then(() => controlsRef.current.get(activeRef.current)?.openPaths(paths)).catch((err) => {
        void dialog.alert({
          title: '파일 열기',
          body: err instanceof Error ? err.message : '파일을 열지 못했습니다.',
        });
      });
    });
  }, [dialog]);

  // 전체화면에서는 탭 줄을 숨긴다 (원본: tabBar().hide()). 탭 아래 본문만 보인다.
  const fullscreen = useFullscreen();

  return (
    <div className="flex h-full min-h-0 flex-col">
      {!fullscreen && (
        <div
          role="tablist"
          className="flex h-10 shrink-0 items-end gap-1 overflow-x-auto overflow-y-hidden border-b border-app-border bg-app-surface px-2"
        >
          {tabs.map((tab) => {
            const info = states[tab.key];
            const selected = tab.key === activeKey;
            const opening = Boolean(tab.initialPath) && (!info || info.opening);
            let label = '새 문서';
            if (info?.path) label = info.name;
            else if (tab.blankNo) label = `새 문서 ${tab.blankNo}`;
            else if (opening) label = tab.initialPath.split(/[\\/]/).pop() || tab.initialPath;
            const hint = dropHint?.key === tab.key ? dropHint : null;
            return (
              <div
                key={tab.key || 'main'}
                role="tab"
                data-tab-key={tab.key}
                aria-selected={selected}
                title={label}
                draggable={tabs.length > 1}
                onClick={() => setActiveKey(tab.key)}
                onDragStart={(event) => {
                  if (event.target instanceof Element && event.target.closest('button')) {
                    event.preventDefault();
                    return;
                  }
                  htmlDragKeyRef.current = tab.key;
                  event.dataTransfer.setData('text/plain', tab.key || 'main');
                  event.dataTransfer.effectAllowed = 'move';
                  setDragKey(tab.key);
                  setActiveKey(tab.key);
                }}
                onDragOver={(event) => {
                  const fromKey = htmlDragKeyRef.current;
                  if (fromKey == null || fromKey === tab.key) return;
                  event.preventDefault();
                  event.dataTransfer.dropEffect = 'move';
                  const rect = event.currentTarget.getBoundingClientRect();
                  const hint = { key: tab.key, after: event.clientX > rect.left + rect.width / 2 };
                  dropHintRef.current = hint;
                  setDropHint(hint);
                }}
                onDrop={(event) => {
                  const fromKey = htmlDragKeyRef.current;
                  if (fromKey == null) return;
                  event.preventDefault();
                  const rect = event.currentTarget.getBoundingClientRect();
                  const after = event.clientX > rect.left + rect.width / 2;
                  setTabs((prev) => moveTab(prev, fromKey, tab.key, after));
                  htmlDragKeyRef.current = null;
                  clearTabDrag();
                }}
                onDragEnd={() => {
                  htmlDragKeyRef.current = null;
                  clearTabDrag();
                }}
                onPointerDown={(event) => {
                  if (event.button !== 0 || tabs.length < 2) return;
                  if (event.target instanceof Element && event.target.closest('button')) return;
                  tabDragRef.current = { key: tab.key, x: event.clientX, y: event.clientY, moved: false };
                  event.currentTarget.setPointerCapture(event.pointerId);
                }}
                onPointerMove={(event) => {
                  const drag = tabDragRef.current;
                  if (!drag || drag.key !== tab.key) return;
                  if (!drag.moved && Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < 5) return;
                  drag.moved = true;
                  setDragKey(drag.key);
                  setActiveKey(drag.key);
                  const hint = hintAt(event.clientX, event.clientY, drag.key);
                  dropHintRef.current = hint;
                  setDropHint(hint);
                }}
                onPointerUp={(event) => {
                  const drag = tabDragRef.current;
                  if (event.currentTarget.hasPointerCapture(event.pointerId)) {
                    event.currentTarget.releasePointerCapture(event.pointerId);
                  }
                  if (!drag?.moved) {
                    clearTabDrag();
                    return;
                  }
                  const hint = hintAt(event.clientX, event.clientY, drag.key) || dropHintRef.current;
                  if (hint) setTabs((prev) => moveTab(prev, drag.key, hint.key, hint.after));
                  clearTabDrag();
                }}
                onPointerCancel={() => clearTabDrag()}
                className={`relative -mb-px flex h-9 min-w-[120px] max-w-[260px] shrink-0 cursor-pointer items-center gap-2 rounded-t-md border border-b-0 border-app-border pl-3 pr-1.5 text-[13px] ${
                  selected ? SELECTED_TAB : IDLE_TAB
                } ${dragKey === tab.key ? 'opacity-60' : ''}`}
              >
                {hint ? (
                  <span
                    aria-hidden="true"
                    className={`pointer-events-none absolute top-1 bottom-1 w-0.5 rounded bg-app-accent ${hint.after ? 'right-0' : 'left-0'}`}
                  />
                ) : null}
                <span className="min-w-0 flex-1 truncate">{label}</span>
                {info?.modified ? <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-app-accent" title="수정됨" /> : null}
                <button
                  type="button"
                  title="닫기 (Ctrl+W)"
                  aria-label="문서 닫기"
                  className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded text-slate-500 hover:bg-slate-200 hover:text-slate-800"
                  onClick={(event) => {
                    event.stopPropagation();
                    void closeTab(tab.key);
                  }}
                >
                  <svg viewBox="0 0 10 10" className="h-2.5 w-2.5" aria-hidden="true">
                    <path d="M1 1l8 8M9 1l-8 8" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" />
                  </svg>
                </button>
              </div>
            );
          })}
          <button
            type="button"
            title="새 탭"
            aria-label="새 탭"
            className="mb-1 inline-flex h-7 w-7 shrink-0 self-center items-center justify-center rounded text-slate-500 hover:bg-slate-200 hover:text-slate-800"
            onClick={openBlankTab}
          >
            <svg viewBox="0 0 12 12" className="h-3 w-3" aria-hidden="true">
              <path d="M6 1v10M1 6h10" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
            </svg>
          </button>
        </div>
      )}

      {tabs.map((tab) => (
        <div
          key={tab.key || 'main'}
          className="flex min-h-0 flex-1 flex-col"
          style={{ display: tab.key === activeKey ? undefined : 'none' }}
        >
          <EditorPage
            tabKey={tab.key}
            active={tab.key === activeKey}
            initialPath={tab.initialPath}
            createNew={tab.createNew}
            onDocChange={handleDocChange}
            onFocusOpenTab={focusLocalDocument}
            onOpenInNewTab={openInNewTab}
            onOpenBlankTab={openBlankTab}
            onRegisterControls={registerControls}
          />
        </div>
      ))}
    </div>
  );
}
