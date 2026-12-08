const { contextBridge, ipcRenderer, webUtils } = require('electron');

/**
 * Native bridge for the Electron window. Everything else goes over the HTTP
 * API (src/lib/apiClient.js), so the same UI also works in a LAN browser, where
 * `window.frame` is simply undefined.
 */
contextBridge.exposeInMainWorld('frame', {
  isElectron: true,  getInfo: () => ipcRenderer.invoke('frame:getInfo'),
  openExternal: (url) => ipcRenderer.invoke('frame:openExternal', url),
  openStateFolder: (sub) => ipcRenderer.invoke('frame:openStateFolder', sub),
  quit: () => ipcRenderer.invoke('frame:quit'),
  /** 창 최소 너비(콘텐츠 기준 px). 하단 막대 단추가 접히기 전까지만 창을 줄일 수 있게 한다. */
  setMinContentWidth: (width) => ipcRenderer.send('frame:setMinContentWidth', Number(width) || 0),
  /** 상단 오른쪽 ? 단추: 스플래시 형태의 정보 창을 연다/닫는다. */
  showAboutSplash: () => ipcRenderer.invoke('frame:showAboutSplash'),
  /** Real path of a dropped File (sandboxed pages cannot read File.path). */
  pathForFile: (file) => webUtils.getPathForFile(file),
  /** 엔진 진행 로그 구독. 해제 함수를 돌려준다. */
  onPdfLog: (handler) => {
    const listener = (_event, payload) => handler(payload);
    ipcRenderer.on('pdf:log', listener);
    return () => ipcRenderer.removeListener('pdf:log', listener);
  },
  /** 새 문서 창을 열고 파일 경로를 넘긴다. */
  openDocumentWindow: (filePath) => ipcRenderer.invoke('frame:openDocumentWindow', filePath),
  /** 이 창을 앞으로 가져온다 (외부에서 연 파일이 이 창에 열렸을 때). */
  focusWindow: () => ipcRenderer.invoke('frame:focusWindow'),
  focusOpenDocument: (filePath) => ipcRenderer.invoke('frame:focusOpenDocument', filePath),
  reserveDocumentOpen: (tabKey, filePath) => ipcRenderer.invoke('frame:reserveDocumentOpen', tabKey, filePath),
  finishDocumentOpen: (tabKey, filePath, openedPath) => ipcRenderer.send('frame:finishDocumentOpen', tabKey, filePath, openedPath),
  setOpenDocumentPath: (tabKey, filePath) => ipcRenderer.send('frame:setOpenDocumentPath', tabKey, filePath),
  forgetDocumentTab: (tabKey) => ipcRenderer.send('frame:forgetDocumentTab', tabKey),
  onActivateDocumentTab: (handler) => {
    const listener = (_event, tabKey) => handler(tabKey);
    ipcRenderer.on('frame:activateDocumentTab', listener);
    return () => ipcRenderer.removeListener('frame:activateDocumentTab', listener);
  },
  /** 창 닫기·종료 요청이 오면 handler 를 부른다. 저장 여부를 묻고 respondClose 로 답한다. */
  onCloseRequest: (handler) => {
    const listener = () => handler();
    ipcRenderer.on('frame:closeRequest', listener);
    return () => ipcRenderer.removeListener('frame:closeRequest', listener);
  },
  respondClose: (proceed) => ipcRenderer.send('frame:closeResponse', proceed === true),
  /**
   * 앱 밖에서 넘어온 파일(인쇄 PDF, 연결 프로그램으로 연 파일)을 받는다.
   * 구독하면 준비됐다고 메인에 알리고, 그동안 쌓인 경로도 이어서 받는다.
   */
  onOpenPaths: (handler) => {
    const listener = (_event, paths) => handler(Array.isArray(paths) ? paths : []);
    ipcRenderer.on('frame:openPaths', listener);
    ipcRenderer.send('frame:openPathsReady');
    return () => ipcRenderer.removeListener('frame:openPaths', listener);
  },
});
