import { useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../../lib/apiClient.js';
import { useMenuPlacement } from '../../lib/menuPlacement.js';

/** Matches pdf_editor.thumbnail_panel.THUMB_SCALE_LEVELS */
const THUMB_SCALE_LEVELS = [55, 95, 135, 165];
const DEFAULT_THUMB_SCALE_LEVEL = 2;

const headerBtnClass =
  'inline-flex h-[26px] w-7 shrink-0 items-center justify-center rounded text-[#333] hover:bg-slate-100 disabled:opacity-40';

function selectionHeaderText(indices) {
  if (!indices.length) return '선택된 페이지 없음';
  const pages = indices.map((index) => index + 1);
  if (pages.length === 1) return `선택한 페이지 1개 (${pages[0]}페이지)`;
  const consecutive = pages.every((page, i) => i === 0 || page === pages[i - 1] + 1);
  if (consecutive) return `선택한 페이지 ${pages.length}개 (${pages[0]}–${pages.at(-1)})`;
  return `선택한 페이지 ${pages.length}개`;
}

function selectionActionLabel(verb, indices, particle = '') {
  if (!indices.length) return verb;
  const target = indices.length === 1 ? `${indices[0] + 1}페이지` : `선택한 ${indices.length}개 페이지`;
  return particle ? `${target}${particle}${verb}` : `${target} ${verb}`;
}

function scopedLabel(verb, indices) {
  if (!indices.length) return verb;
  if (indices.length === 1) return `${indices[0] + 1}페이지 ${verb}`;
  return `선택한 ${indices.length}개 페이지 ${verb}`;
}

function ocrLabel(indices) {
  if (!indices.length) return 'OCR 실행';
  if (indices.length === 1) return `${indices[0] + 1}페이지 OCR 실행`;
  return `선택된 ${indices.length}개 페이지 OCR 실행`;
}

/**
 * Tiny ThumbnailPanel port: multi-select, header actions, context menu, reorder drag, file drop.
 *
 * @param {{
 *   docOpen: boolean,
 *   thumbs: string[],
 *   pageIndex: number,
 *   pageCount: number,
 *   pageStep?: number,
 *   clipboardCount?: number,
 *   pageClipImageFp?: string | null,
 *   onClipboardRefresh?: (() => void) | null,
 *   onSelectPage: (index: number) => void,
 *   onAction: (action: { type: string, indices?: number[], targetIndex?: number, degrees?: number, paths?: string[], preferImage?: boolean, preferText?: boolean, textKind?: string | null }) => void,
 * }} props
 */
export default function ThumbnailPanel({
  docOpen,
  thumbs,
  pageIndex,
  pageCount,
  pageStep = 1,
  clipboardCount = 0,
  pageClipImageFp = null,
  onClipboardRefresh = null,
  pending = null,
  onSelectPage,
  onAction,
}) {
  const [selected, setSelected] = useState(/** @type {number[]} */ ([]));
  const [scaleLevel, setScaleLevel] = useState(DEFAULT_THUMB_SCALE_LEVEL);
  const [menu, setMenu] = useState(/** @type {null | { x: number, y: number, insertIndex: number, indices: number[] }} */ (null));
  const [clipboardHasImage, setClipboardHasImage] = useState(false);
  const [clipboardImageFp, setClipboardImageFp] = useState(/** @type {string | null} */ (null));
  const [clipboardTextKind, setClipboardTextKind] = useState(
    /** @type {null | 'html' | 'markdown' | 'json' | 'txt'} */ (null),
  );
  const [dragOverIndex, setDragOverIndex] = useState(/** @type {number | null} */ (null));
  const anchorRef = useRef(0);
  const listRef = useRef(null);
  const menuRef = useMenuPlacement(Boolean(menu), menu?.x ?? 0, menu?.y ?? 0);
  const itemRefs = useRef(/** @type {(HTMLButtonElement | null)[]} */ ([]));
  // 빈 영역 드래그(사각형 선택) 상태. 원본 ThumbnailListWidget 의 rubber band 와 같다.
  const bandDragRef = useRef(/** @type {null | { origin: {x: number, y: number}, base: number[], additive: boolean, moved: boolean, lastCurrent: number }} */ (null));
  const [bandRect, setBandRect] = useState(/** @type {null | { left: number, top: number, width: number, height: number }} */ (null));

  const thumbWidth = THUMB_SCALE_LEVELS[Math.max(0, Math.min(THUMB_SCALE_LEVELS.length, scaleLevel) - 1)];
  // 파일을 여러 개 추가하는 동안, 들어올 자리에 미리 보여 주는 빈 카드. 파일이 처리될 때마다 하나씩 줄어든다.
  const skeletons = pending
    ? Array.from({ length: Math.max(0, Math.min(pending.count, 50)) }, (_, k) => (
        <div
          key={`pending-${k}`}
          data-thumb-pending="1"
          className="mb-2 block w-full rounded-md border border-dashed border-slate-300 bg-white p-1"
        >
          <div
            className="mx-auto animate-pulse bg-slate-100"
            style={{ width: thumbWidth, height: Math.max(45, Math.round(thumbWidth * 1.4)) }}
          />
          <div className="pt-1 text-center text-xs text-slate-300">…</div>
        </div>
      ))
    : null;

  useEffect(() => {
    if (!docOpen || pageCount <= 0) {
      setSelected([]);
      return;
    }
    setSelected((prev) => {
      const next = prev.filter((index) => index >= 0 && index < pageCount);
      if (next.length) return next;
      return [Math.max(0, Math.min(pageIndex, pageCount - 1))];
    });
  }, [docOpen, pageCount, pageIndex]);

  // 원본 ThumbnailListWidget.scroll_to_row(EnsureVisible)와 같다:
  // 뷰어에서 쪽이 바뀌면(이전/다음, 쪽 번호 입력, 검색 등) 현재 썸네일이 보이도록만 스크롤한다.
  // 이미 보이면 목록을 움직이지 않는다.
  useEffect(() => {
    if (!docOpen) return;
    const list = listRef.current;
    const item = itemRefs.current[pageIndex];
    if (!list || !item) return;
    const listRect = list.getBoundingClientRect();
    const itemRect = item.getBoundingClientRect();
    if (itemRect.top < listRect.top) {
      list.scrollTop -= listRect.top - itemRect.top;
    } else if (itemRect.bottom > listRect.bottom) {
      list.scrollTop += itemRect.bottom - listRect.bottom;
    }
  }, [docOpen, pageIndex, thumbs.length]);

  useEffect(() => {
    if (!menu) return undefined;
    const close = () => setMenu(null);
    window.addEventListener('click', close);
    window.addEventListener('blur', close);
    window.addEventListener('resize', close);
    return () => {
      window.removeEventListener('click', close);
      window.removeEventListener('blur', close);
      window.removeEventListener('resize', close);
    };
  }, [menu]);

  // 원본 ThumbnailListWidget.wheelEvent: Ctrl+휠로 썸네일 크기 단계를 바꾼다.
  // 브라우저 기본 확대/축소를 막아야 하므로 네이티브 리스너(passive: false)를 직접 건다.
  useEffect(() => {
    const list = listRef.current;
    if (!list) return undefined;
    function onCtrlWheel(event) {
      if (!event.ctrlKey || !event.deltaY) return;
      event.preventDefault();
      changeScale(event.deltaY < 0 ? 1 : -1);
    }
    list.addEventListener('wheel', onCtrlWheel, { passive: false });
    return () => list.removeEventListener('wheel', onCtrlWheel);
  }, []);

  const sortedSelected = useMemo(() => [...selected].sort((a, b) => a - b), [selected]);

  function selectOnly(index) {
    setSelected([index]);
    anchorRef.current = index;
    onSelectPage(index);
  }

  function toggleSelect(index) {
    setSelected((prev) => {
      const has = prev.includes(index);
      const next = has ? prev.filter((value) => value !== index) : [...prev, index].sort((a, b) => a - b);
      return next.length ? next : [index];
    });
    anchorRef.current = index;
    onSelectPage(index);
  }

  function rangeSelect(index) {
    const from = anchorRef.current;
    const start = Math.min(from, index);
    const end = Math.max(from, index);
    const next = [];
    for (let i = start; i <= end; i += 1) next.push(i);
    setSelected(next);
    onSelectPage(index);
  }

  function onItemClick(event, index) {
    if (event.shiftKey) rangeSelect(index);
    else if (event.ctrlKey || event.metaKey) toggleSelect(index);
    else selectOnly(index);
  }

  function probeClipboard() {
    // 메뉴를 연 직후 상태를 비우지 않는다 — Electron 45 클립보드 조회가 끝날 때까지
    // 「붙여넣기」가 잠깐 비활성으로 깜빡이지 않게 한다.
    // 다른 창에서 복사한 쪽 수도 여기서 다시 읽어, 이 창 메뉴가 회색으로 남지 않게 한다.
    onClipboardRefresh?.();
    void Promise.all([
      api('pdf.clipboardImageAvailable').catch(() => null),
      api('pdf.clipboardTextAvailable').catch(() => null),
    ]).then(([image, text]) => {
      setClipboardHasImage(Boolean(image?.available));
      setClipboardImageFp(image?.fingerprint || null);
      setClipboardTextKind(text?.available && text?.kind ? text.kind : null);
    });
  }

  // 쪽 복사 이후에 클립보드 이미지가 바뀐 경우에만 이미지를 우선한다.
  const preferClipboardImage =
    clipboardHasImage && (clipboardCount <= 0 || clipboardImageFp !== pageClipImageFp);
  const preferClipboardText =
    Boolean(clipboardTextKind) && clipboardCount <= 0 && !preferClipboardImage;

  const textPasteLabel =
    clipboardTextKind === 'markdown'
      ? 'Markdown'
      : clipboardTextKind === 'json'
        ? 'JSON'
        : clipboardTextKind === 'html'
          ? 'HTML'
          : clipboardTextKind === 'txt'
            ? '텍스트'
            : '';

  function openMenu(event, index) {
    event.preventDefault();
    event.stopPropagation();
    const indices = selected.includes(index) ? sortedSelected : [index];
    if (!selected.includes(index)) {
      setSelected([index]);
      onSelectPage(index);
    }
    setMenu({
      x: event.clientX,
      y: event.clientY,
      insertIndex: index,
      indices,
    });
    probeClipboard();
  }

  function openEmptyMenu(event) {
    event.preventDefault();
    setMenu({
      x: event.clientX,
      y: event.clientY,
      insertIndex: pageCount,
      indices: sortedSelected,
    });
    probeClipboard();
  }

  function run(type, extra = {}) {
    setMenu(null);
    onAction({ type, indices: sortedSelected, ...extra });
  }

  function changeScale(step) {
    setScaleLevel((prev) => Math.max(1, Math.min(THUMB_SCALE_LEVELS.length, prev + step)));
  }

  /** 목록에 보이는 썸네일 대략 개수 — PageUp/Down 점프 폭. */
  function visibleThumbStep() {
    const list = listRef.current;
    if (!list || pageCount < 1) return 1;
    const sample = itemRefs.current.find(Boolean);
    const rowH = sample ? Math.max(24, sample.offsetHeight) : 80;
    return Math.max(1, Math.floor(list.clientHeight / rowH));
  }

  function moveCurrentBy(pageDelta) {
    if (!docOpen || pageCount <= 0) return;
    let next = Math.max(0, Math.min(pageCount - 1, pageIndex + pageDelta));
    // 두 쪽 보기: 본문 goTo 가 짝수 쪽으로 맞추므로 썸네일 이동도 짝수에 맞춘다.
    if (pageStep > 1) next -= next % pageStep;
    if (next === pageIndex && selected.length === 1 && selected[0] === next) return;
    selectOnly(next);
  }

  // 원본 ThumbnailListWidget.keyPressEvent + 일반 PDF 뷰어 관례:
  // Ctrl+Z/Y, Ctrl+A, Esc, Delete — 그리고 ↑↓←→ / Page / Home / End 로 쪽 이동.
  function onPanelKeyDown(event) {
    const ctrl = event.ctrlKey || event.metaKey;
    const key = event.key.toLowerCase();
    if (ctrl && key === 'z' && !event.shiftKey) {
      if (!docOpen) return;
      event.preventDefault();
      event.stopPropagation();
      onAction({ type: 'undo' });
      return;
    }
    if (ctrl && (key === 'y' || (key === 'z' && event.shiftKey))) {
      if (!docOpen) return;
      event.preventDefault();
      event.stopPropagation();
      onAction({ type: 'redo' });
      return;
    }
    if (ctrl && key === 'a') {
      if (!docOpen || pageCount <= 0) return;
      event.preventDefault();
      event.stopPropagation();
      setSelected(Array.from({ length: pageCount }, (_, i) => i));
      return;
    }
    if (event.key === 'Escape') {
      setSelected([]);
      return;
    }
    if (event.key === 'Delete' || event.key === 'Backspace') {
      if (!docOpen || !sortedSelected.length) return;
      event.preventDefault();
      event.stopPropagation();
      run('delete');
      return;
    }

    if (!docOpen || pageCount <= 0) return;
    if (ctrl || event.altKey || event.metaKey) return;

    if (event.key === 'ArrowUp' || event.key === 'ArrowLeft') {
      event.preventDefault();
      event.stopPropagation();
      moveCurrentBy(-Math.max(1, pageStep));
      return;
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowRight') {
      event.preventDefault();
      event.stopPropagation();
      moveCurrentBy(Math.max(1, pageStep));
      return;
    }
    if (event.key === 'PageUp') {
      event.preventDefault();
      event.stopPropagation();
      moveCurrentBy(-visibleThumbStep());
      return;
    }
    if (event.key === 'PageDown') {
      event.preventDefault();
      event.stopPropagation();
      moveCurrentBy(visibleThumbStep());
      return;
    }
    if (event.key === 'Home') {
      event.preventDefault();
      event.stopPropagation();
      moveCurrentBy(-pageCount);
      return;
    }
    if (event.key === 'End') {
      event.preventDefault();
      event.stopPropagation();
      moveCurrentBy(pageCount);
      return;
    }
  }

  function focusPanelList() {
    listRef.current?.focus({ preventScroll: true });
  }

  function listContentPoint(clientX, clientY) {
    const list = listRef.current;
    const rect = list.getBoundingClientRect();
    return { x: clientX - rect.left, y: clientY - rect.top + list.scrollTop };
  }

  // 썸네일 버튼이 아닌 빈 영역(카드 사이 여백 포함)에서 누르면 사각형 선택을 시작한다.
  function onListMouseDown(event) {
    if (event.button !== 0 || !docOpen || pageCount <= 0) return;
    if (event.target instanceof Element && event.target.closest('button')) return;
    const additive = event.ctrlKey || event.metaKey;
    const origin = listContentPoint(event.clientX, event.clientY);
    bandDragRef.current = {
      origin,
      base: additive ? sortedSelected : [],
      additive,
      moved: false,
      lastCurrent: pageIndex,
    };
    if (!additive) setSelected([]);
    window.addEventListener('mousemove', onBandMove);
    window.addEventListener('mouseup', onBandUp);
  }

  function onBandMove(event) {
    const drag = bandDragRef.current;
    const list = listRef.current;
    if (!drag || !list) return;
    const cur = listContentPoint(event.clientX, event.clientY);
    if (!drag.moved && Math.hypot(cur.x - drag.origin.x, cur.y - drag.origin.y) < 4) return;
    drag.moved = true;
    const left = Math.min(drag.origin.x, cur.x);
    const right = Math.max(drag.origin.x, cur.x);
    const top = Math.min(drag.origin.y, cur.y);
    const bottom = Math.max(drag.origin.y, cur.y);
    setBandRect({ left, top, width: right - left, height: bottom - top });

    const listRect = list.getBoundingClientRect();
    const hits = [];
    for (let i = 0; i < pageCount; i += 1) {
      const element = itemRefs.current[i];
      if (!element) continue;
      const r = element.getBoundingClientRect();
      const t = r.top - listRect.top + list.scrollTop;
      const b = t + r.height;
      const l = r.left - listRect.left;
      const rt = l + r.width;
      if (rt >= left && l <= right && b >= top && t <= bottom) hits.push(i);
    }
    const next = drag.additive ? [...new Set([...drag.base, ...hits])].sort((a, b) => a - b) : hits;
    setSelected(next);
    if (hits.length) {
      const current = Math.max(...hits);
      if (current !== drag.lastCurrent) {
        drag.lastCurrent = current;
        onSelectPage(current);
      }
    }
  }

  function onBandUp() {
    const drag = bandDragRef.current;
    bandDragRef.current = null;
    window.removeEventListener('mousemove', onBandMove);
    window.removeEventListener('mouseup', onBandUp);
    setBandRect(null);
    // 제자리 클릭(이동 없음)이면 현재 쪽만 남긴다. 원본 clear_selection_except_current 와 같다.
    if (drag && !drag.moved && !drag.additive) setSelected([pageIndex]);
  }

  function onDragStart(event, index) {
    const indices = selected.includes(index) ? sortedSelected : [index];
    if (!selected.includes(index)) {
      setSelected([index]);
      onSelectPage(index);
    }
    event.dataTransfer.setData('application/x-tiny-pages', JSON.stringify(indices));
    event.dataTransfer.effectAllowed = 'move';
  }

  async function onDropAt(event, targetIndex) {
    event.preventDefault();
    // Sandboxed renderer cannot read File.path; use Preload's pathForFile.
    if (event.dataTransfer.files?.length) {
      const files = Array.from(event.dataTransfer.files);
      const paths = await Promise.all(
        files.map((file) => window.frame?.pathForFile?.(file) || null),
      );
      const validPaths = paths.filter(Boolean);
      if (validPaths.length) {
        onAction({ type: 'insertFiles', paths: validPaths, targetIndex });
        return;
      }
      // pathForFile 를 쓸 수 없으면 파일 선택 대화상자로
      onAction({ type: 'insertFiles', targetIndex });
      return;
    }
    try {
      const raw = event.dataTransfer.getData('application/x-tiny-pages');
      const indices = JSON.parse(raw || '[]');
      if (Array.isArray(indices) && indices.length) {
        // 드래그 이동 목표 위치 보정 로직 (원본 Tiny 동작과 동일)
        const movedIndices = indices.map(Number);
        const selected = [...movedIndices].sort((a, b) => a - b);
        
        let adjustedTargetIndex = targetIndex;
        
        // 연속된 범위인지 확인
        const isContiguous = selected.every(
          (val, idx) => idx === 0 || val === selected[idx - 1] + 1
        );
        
        if (isContiguous) {
          const first = selected[0];
          const last = selected[selected.length - 1];
          // 선택한 범위 내에 drop하면 마지막 페이지 다음으로 이동
          if (first < targetIndex && targetIndex <= last + 1) {
            adjustedTargetIndex = last + 1;
          }
        }
        
        onAction({ type: 'movePages', indices: movedIndices, targetIndex: adjustedTargetIndex });
      }
    } catch (e) {
      console.error('onDropAt error:', e);
    }
  }

  const menuIndices = menu?.indices ?? [];
  const insertAt = (menu?.insertIndex ?? 0) + 1;

  return (
    <aside className="flex w-64 shrink-0 flex-col border-r border-[#cccccc] bg-white">
      <div className="flex h-[34px] items-center gap-0.5 border-b border-[#cccccc] px-1">
        <span className="min-w-0 flex-1 truncate px-1 text-xs font-medium text-[#333]">썸네일</span>
        <button type="button" className={headerBtnClass} title="썸네일 축소" disabled={scaleLevel <= 1} onClick={() => changeScale(-1)}>
          −
        </button>
        <button
          type="button"
          className={headerBtnClass}
          title="썸네일 확대"
          disabled={scaleLevel >= THUMB_SCALE_LEVELS.length}
          onClick={() => changeScale(1)}
        >
          +
        </button>
      </div>

      <div
        ref={listRef}
        data-thumb-nav=""
        tabIndex={0}
        className={`relative min-h-0 flex-1 p-2 outline-none ${
          // 빈 문서에서는 안내 문구·드롭만 있으므로 세로 스크롤이 생기지 않게 한다.
          pageCount > 0 || pending ? 'overflow-auto' : 'overflow-hidden'
        }`}
        title="페이지를 드래그해 순서를 바꾸거나, 파일을 끌어다 놓으세요"
        onKeyDown={onPanelKeyDown}
        onMouseDown={(event) => {
          // 목록이 키보드 포커스를 갖게 해서 ↑↓ 이동이 바로 되게 한다.
          if (event.button === 0) focusPanelList();
          onListMouseDown(event);
        }}
        onContextMenu={openEmptyMenu}
        onDragOver={(event) => {
          event.preventDefault();
          // 전체 리스트 영역에서 드래그 위치를 계산해 dragOverIndex를 업데이트
          const list = listRef.current;
          if (!list) return;
          const rect = list.getBoundingClientRect();
          const relativeY = event.clientY - rect.top + list.scrollTop;
          
          // 썸네일 중에서 마우스 위치에 해당하는 index를 찾기
          let found = false;
          for (let i = 0; i < pageCount; i += 1) {
            const element = itemRefs.current[i];
            if (!element) continue;
            const elemRect = element.getBoundingClientRect();
            const elemTop = elemRect.top - rect.top + list.scrollTop;
            const elemBottom = elemTop + elemRect.height;
            if (relativeY >= elemTop && relativeY < elemBottom) {
              const centerY = elemTop + elemRect.height / 2;
              const newIndex = relativeY < centerY ? i : i + 1;
              setDragOverIndex(newIndex);
              found = true;
              break;
            }
          }
          // 모든 페이지 아래 영역
          if (!found) {
            setDragOverIndex(pageCount);
          }
          event.dataTransfer.dropEffect = event.dataTransfer.types.includes('Files') ? 'copy' : 'move';
        }}
        onDrop={(event) => {
          // dragOverIndex를 먼저 읽은 후 onDropAt 호출
          const targetIdx = dragOverIndex ?? pageCount;
          void onDropAt(event, targetIdx);
          setDragOverIndex(null);
        }}
        onDragLeave={(event) => {
          // 리스트 div 자체를 떠날 때만 리셋 (자식 요소로 이동할 때는 리셋하지 않음)
          if (event.target === listRef.current) {
            setDragOverIndex(null);
          }
        }}
      >
        {!docOpen && !pending ? (
          <div className="pointer-events-none absolute inset-0 flex items-center justify-center p-2">
            <p className="text-center text-sm text-slate-400">
              Drag & Drop files here.
            </p>
          </div>
        ) : pageCount === 0 && !pending ? (
          <div className="pointer-events-none absolute inset-0 flex items-center justify-center p-2">
            <p className="text-center text-sm text-slate-400">
              Drag & Drop files here.
            </p>
          </div>
        ) : (
          thumbs.map((src, index) => {
            const isSelected = selected.includes(index);
            const isCurrent = index === pageIndex;
            const showLine = dragOverIndex === index;
            return (
              <div key={index}>
              {pending && pending.at === index ? skeletons : null}
              <div className="relative">
                {showLine ? <DropLine /> : null}
                <button
                  ref={(element) => {
                    itemRefs.current[index] = element;
                  }}
                  type="button"
                  tabIndex={-1}
                  aria-current={isCurrent ? 'page' : undefined}
                  draggable
                  onClick={(event) => {
                    onItemClick(event, index);
                    focusPanelList();
                  }}
                  onContextMenu={(event) => openMenu(event, index)}
                  onDragStart={(event) => onDragStart(event, index)}
                  className={`mb-2 block w-full rounded-md text-left ${
                    // 테두리와 여백의 합을 유지해 현재 쪽이 바뀌어도 썸네일이 움직이지 않는다.
                    isCurrent ? 'border-[3px] border-app-accentText p-0.5' : `border p-1 ${isSelected ? 'border-app-accent' : 'border-[#666666]'}`
                  } ${isSelected ? 'bg-[#ebebeb]' : 'bg-white hover:bg-slate-50'}`}
                >
                  <div
                    className="mx-auto flex items-center justify-center overflow-hidden bg-slate-100"
                    style={{ width: thumbWidth, height: Math.max(45, Math.round(thumbWidth * 1.4)) }}
                  >
                    {src ? (
                      <img src={src} alt="" className="max-h-full max-w-full" draggable={false} />
                    ) : (
                      <span className="text-xs text-slate-400">{index + 1}</span>
                    )}
                  </div>
                  <div className={`pt-1 text-center text-xs ${isCurrent ? 'font-bold text-app-accentText' : 'text-slate-500'}`}>
                    {index + 1}
                  </div>
                </button>
              </div>
              </div>
            );
          })
        )}
        {pending && (pending.at >= thumbs.length || !thumbs.length) ? skeletons : null}
        {/* 빈 문서(쪽 0)는 넣을 자리가 하나뿐이라 삽입 라인을 그리지 않는다. */}
        {dragOverIndex === pageCount && docOpen && pageCount > 0 ? (
          <DropLine className="relative -top-1" />
        ) : null}
        {bandRect ? (
          <div
            className="pointer-events-none absolute z-20 border border-app-accent bg-app-accent/20"
            style={{ left: bandRect.left, top: bandRect.top, width: bandRect.width, height: bandRect.height }}
          />
        ) : null}
      </div>

      {menu ? (
        <div
          ref={menuRef}
          className="fixed z-[3000] min-w-[220px] rounded-md border border-[#cccccc] bg-white py-1 text-[12px] text-[#222] shadow-lg"
          onClick={(event) => event.stopPropagation()}
          onContextMenu={(event) => event.preventDefault()}
        >
          <MenuItem onClick={() => run('undo')} shortcut="Ctrl+Z">되돌리기</MenuItem>
          <MenuItem onClick={() => run('redo')} shortcut="Ctrl+Y">재실행</MenuItem>
          <div className="my-1 h-px bg-[#e8e8e8]" />
          <div className="px-3 py-1.5 text-[11px] text-slate-500">{selectionHeaderText(menuIndices)}</div>
          <div className="my-1 h-px bg-[#e8e8e8]" />
          <MenuItem disabled={!menuIndices.length} onClick={() => run('copy', { indices: menuIndices })}>
            {selectionActionLabel('복사', menuIndices)}
          </MenuItem>
          <MenuItem disabled={!menuIndices.length} onClick={() => run('cut', { indices: menuIndices })}>
            {selectionActionLabel('잘라내기', menuIndices)}
          </MenuItem>
          <MenuItem disabled={!menuIndices.length} onClick={() => run('copyPagesImage', { indices: menuIndices })}>
            {selectionActionLabel('클립보드로 저장', menuIndices, '를 ')}
          </MenuItem>
          <MenuItem disabled={!menuIndices.length} onClick={() => run('exportImages', { indices: menuIndices })}>
            {selectionActionLabel('이미지로 저장', menuIndices, '를 ')}
          </MenuItem>
          <MenuItem disabled={!menuIndices.length} onClick={() => run('exportPdf', { indices: menuIndices })}>
            {selectionActionLabel('새 파일로 저장', menuIndices, '를 ')}
          </MenuItem>
          <MenuItem disabled={!menuIndices.length} onClick={() => run('exportHwpx', { indices: menuIndices })}>
            {selectionActionLabel('HWPX로 저장', menuIndices, '를 ')}
          </MenuItem>
          <div className="my-1 h-px bg-[#e8e8e8]" />
          <MenuItem disabled={!menuIndices.length} onClick={() => run('delete', { indices: menuIndices })}>
            {selectionActionLabel('삭제', menuIndices)}
          </MenuItem>
          <MenuItem disabled={!menuIndices.length} onClick={() => run('rotate', { indices: menuIndices, degrees: 90 })}>
            {selectionActionLabel('시계 방향 회전', menuIndices)}
          </MenuItem>
          <MenuItem disabled={!menuIndices.length} onClick={() => run('rotate', { indices: menuIndices, degrees: -90 })}>
            {selectionActionLabel('반시계 방향 회전', menuIndices)}
          </MenuItem>
          <div className="my-1 h-px bg-[#e8e8e8]" />
          <div className="px-3 py-1.5 text-[11px] text-slate-500">이 위치에 삽입 (페이지 {insertAt} 앞)</div>
          <MenuItem
            disabled={clipboardCount <= 0 && !clipboardHasImage && !clipboardTextKind}
            onClick={() =>
              run('paste', {
                targetIndex: menu.insertIndex,
                preferImage: preferClipboardImage,
                preferText: preferClipboardText,
                textKind: preferClipboardText ? clipboardTextKind : null,
              })
            }
          >
            {preferClipboardImage
              ? `여기에 이미지 붙여넣기 (페이지 ${insertAt} 앞)`
              : clipboardCount > 0
                ? `여기에 ${clipboardCount}페이지 붙여넣기 (페이지 ${insertAt} 앞)`
                : preferClipboardText
                  ? `여기에 ${textPasteLabel} 붙여넣기 (페이지 ${insertAt} 앞)`
                  : `여기에 붙여넣기 (페이지 ${insertAt} 앞)`}
          </MenuItem>
          <MenuItem onClick={() => run('insertBlank', { targetIndex: menu.insertIndex })}>
            {`빈 페이지 삽입 (페이지 ${insertAt} 앞)`}
          </MenuItem>
          <MenuItem onClick={() => run('insertFiles', { targetIndex: menu.insertIndex })}>
            {`파일 삽입 (페이지 ${insertAt} 앞)`}
          </MenuItem>
          <div className="my-1 h-px bg-[#e8e8e8]" />
          <MenuItem disabled={!menuIndices.length} onClick={() => run('ocr', { indices: menuIndices })}>
            {ocrLabel(menuIndices)}
          </MenuItem>
          <MenuItem disabled={!pageCount} onClick={() => run('ocrAll')}>
            전체페이지 OCR 실행
          </MenuItem>
          <div className="my-1 h-px bg-[#e8e8e8]" />
          <MenuItem disabled={!menuIndices.length} onClick={() => run('pii', { indices: menuIndices })}>
            {scopedLabel('개인정보 제거', menuIndices)}
          </MenuItem>
          <MenuItem disabled={!pageCount} onClick={() => run('piiAll')}>
            전체 페이지 개인정보 제거
          </MenuItem>
          <div className="my-1 h-px bg-[#e8e8e8]" />
          <MenuItem disabled={!menuIndices.length} onClick={() => run('print', { indices: menuIndices })}>
            {scopedLabel('인쇄', menuIndices)}
          </MenuItem>
          <MenuItem disabled={!pageCount} onClick={() => run('printAll')}>
            전체 페이지 인쇄
          </MenuItem>
        </div>
      ) : null}
    </aside>
  );
}

function MenuItem({ children, disabled, onClick, shortcut }) {
  return (
    <button
      type="button"
      disabled={disabled}
      className="flex w-full items-center gap-6 px-3 py-1.5 text-left hover:bg-[#f0f0f0] disabled:cursor-default disabled:text-slate-400 disabled:hover:bg-transparent"
      onClick={onClick}
    >
      <span>{children}</span>
      {shortcut ? <span className="ml-auto text-[11px] text-slate-400">{shortcut}</span> : null}
    </button>
  );
}

/** 원본 _DropIndicatorOverlay 와 같은 삽입 표시선(양 끝 눈금 포함). */
function DropLine({ className = 'absolute left-0 right-0 -top-1' }) {
  return (
    <div className={`pointer-events-none z-10 h-[2px] bg-app-accent ${className}`}>
      <span className="absolute -top-[2px] left-0 h-[6px] w-[2px] bg-app-accent" />
      <span className="absolute -top-[2px] right-0 h-[6px] w-[2px] bg-app-accent" />
    </div>
  );
}
