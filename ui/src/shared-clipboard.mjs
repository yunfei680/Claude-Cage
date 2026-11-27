export async function copyGuestText({ request, sendCopy, valid }) {
  const before = await request({ phase: "prepare" });
  if (!valid() || typeof before.revision !== "number" || typeof before.session !== "string") throw new Error("复制窗口已变化，请重新选择文本。");
  await sendCopy();
  if (!valid()) throw new Error("复制窗口已变化，请重新选择文本。");
  const result = await request({ phase: "read", revision: before.revision, session: before.session });
  if (!valid() || result.session !== before.session || result.revision === before.revision || typeof result.text !== "string") {
    throw new Error("未收到新的选中文本，请重新选择后复制。");
  }
  return { text: result.text };
}

// A guest whose clipboard service keeps failing, for example while its
// components wait for an update, must not be hit every 1.5 seconds.
export const clipboardReconnectDelay = failures => Math.min(1500 * 2 ** Math.max(0, failures), 30000);

// Clipboard managers, input methods and chat apps open the host clipboard to
// read every copy. The native side reports that as busy instead of guessing:
// read again shortly, without reconnecting the guest.
export const clipboardBusyRetryDelay = 40;
// An explicit paste rereads a clipboard that keeps changing or stays busy,
// but must not wait for it forever.
export const clipboardSyncRounds = 50;

// Writes meet a held clipboard too, and the native side reports them busy in
// the same way: write again shortly, as often as an explicit paste rereads.
// A write that `current` no longer wants is returned as it is.
export async function writeHostClipboard(native, request, { current = () => true, wait = ms => new Promise(resolve => setTimeout(resolve, ms)) } = {}) {
  for (let round = 1; ; round++) {
    const result = await native("clipboardSyncWrite", request);
    if (result?.busy !== true || !current()) return result;
    if (round >= clipboardSyncRounds) throw new Error("本机剪贴板正被其他程序占用，请稍后重新复制。");
    await wait(clipboardBusyRetryDelay);
    if (!current()) return result;
  }
}

// One connection owns clipboard synchronization for the workbench window,
// including while its remote canvas is hidden or the window is unfocused.
export function shareClipboard({ connect, native, onStatus, setActive, interval = 300, schedule = setTimeout, isVisible = () => true }) {
  let socket, timer, retry, disposed = false, revision, generation = 0, guestReady = false, guestSession, failures = 0;
  let visible = Boolean(isVisible());
  let polling, writes = Promise.resolve(), lastPayload = "", serial = 0, errorShown = false, acknowledgedRevision;
  // A host copy that was read but never reached the guest. The native side
  // may already count it as seen, so the next read asks for it in full.
  let undelivered = false;
  let sessionGeneration = 0, deferredFiles, busyTimer;
  let sessionController = new AbortController();
  const cancelBusyRetry = () => { if (busyTimer !== undefined) { clearTimeout(busyTimer); busyTimer = undefined; } };
  // Background rereads stop with the window, like polling; showing it again
  // reads the clipboard once more, and the busy copy is still undelivered.
  const retryBusy = initial => {
    if (disposed || !visible || busyTimer !== undefined) return;
    busyTimer = setTimeout(() => { busyTimer = undefined; if (visible) void poll(initial).catch(warn); }, clipboardBusyRetryDelay);
  };
  const acknowledgements = new Map();
  const fileReferences = new Map();
  const retainFiles = value => {
    const id = value?.files;
    if (typeof id !== "string") return () => {};
    fileReferences.set(id, (fileReferences.get(id) || 0) + 1);
    return () => {
      const remaining = fileReferences.get(id) - 1;
      if (remaining) { fileReferences.set(id, remaining); return; }
      fileReferences.delete(id);
      void native("clipboardSyncRelease", { files: id }).catch(() => {});
    };
  };
  const disconnected = () => new Error("剪贴板连接已变化，请确认客机已连接后重新粘贴。");
  const invalidateSession = () => {
    generation++; sessionGeneration++;
    sessionController.abort(); sessionController = new AbortController();
    guestReady = false; revision = undefined; acknowledgedRevision = undefined; deferredFiles = undefined; lastPayload = "";
    polling = undefined; writes = Promise.resolve(); cancelBusyRetry();
    for (const pending of acknowledgements.values()) pending.reject();
    acknowledgements.clear();
    setActive(false);
    void native("clipboardSyncCancel").catch(() => {});
  };
  const requireSession = signal => {
    if (disposed || signal.aborted || !guestReady || socket?.readyState !== 1) throw disconnected();
  };
  const waitForSession = (work, signal) => new Promise((resolve, reject) => {
    const abort = () => { signal.removeEventListener("abort", abort); reject(disconnected()); };
    Promise.resolve(work).then(resolve, reject).finally(() => signal.removeEventListener("abort", abort));
    if (signal.aborted) abort();
    else signal.addEventListener("abort", abort, { once: true });
  });
  const warn = () => { if (!disposed && !errorShown) { errorShown = true; onStatus("剪贴板共享暂未完成。请检查文件和大小；若格式无法安全清理，可在设置→通用中明确允许原样传递，元数据可能保留。"); } };
  const send = (connection, content) => new Promise((resolve, reject) => {
    const id = ++serial;
    const timeout = setTimeout(() => { acknowledgements.delete(id); reject(new Error("Clipboard acknowledgement timed out")); }, 8000);
    acknowledgements.set(id, { resolve: () => { clearTimeout(timeout); resolve(); }, reject: () => { clearTimeout(timeout); reject(new Error("Clipboard disconnected")); } });
    try { connection.send(JSON.stringify({ ...content, serial: id })); }
    catch { acknowledgements.get(id)?.reject(); acknowledgements.delete(id); }
  });
  const payload = value => typeof value.text === "string" ? { text: value.text }
    : typeof value.png === "string" ? { png: value.png }
      : typeof value.files === "string" ? { files: value.files } : null;
  // Host files are read only for an explicit paste. Background polling asks
  // the native shell to report a file selection without opening its files.
  const readHost = async (initial = false, explicit = false) => {
    if (disposed || !guestReady || socket?.readyState !== 1) return;
    const currentSocket = socket, currentGeneration = generation, session = sessionGeneration;
    let releaseFiles = () => {};
    try {
      const current = await native("clipboardRevision");
      if (typeof current !== "number") throw new Error("Clipboard revision unavailable");
      if (!initial && current === revision && (current === acknowledgedRevision || !explicit && current === deferredFiles)) return;
      const whole = initial || undelivered;
      const value = await native("clipboardSyncRead", explicit ? (whole ? { initial: true } : {}) : (whole ? { defer_files: true, initial: true } : { defer_files: true }));
      if (value?.busy === true) {
        // The copy is not empty, it is only locked for a moment. Sending an
        // empty guess would make the next paste insert nothing.
        if (disposed || socket !== currentSocket || currentGeneration !== generation) return;
        undelivered = true;
        if (!explicit) retryBusy(initial);
        return "busy";
      }
      releaseFiles = retainFiles(value);
      const deferred = value?.files_pending === true;
      if (deferred && explicit) throw new Error("Clipboard files were not read");
      if (!initial && value?.unchanged === true) {
        const finalRevision = await native("clipboardRevision");
        if (disposed || !guestReady || socket !== currentSocket || currentGeneration !== generation ||
            value.revision !== finalRevision) return;
        revision = value.revision;
        acknowledgedRevision = value.revision;
        setActive(true);
        errorShown = false;
        failures = 0;
        return;
      }
      // The guest only reports its own copies after a first host message, and
      // must not keep pasting an older selection while host files wait.
      const content = deferred ? { text: "" } : payload(value);
      const finalRevision = await native("clipboardRevision");
      if (disposed || !guestReady || socket !== currentSocket || currentGeneration !== generation ||
          value.revision !== finalRevision) { undelivered = true; return; }
      revision = value.revision;
      if (!content) throw new Error("Clipboard content unavailable");
      const encoded = JSON.stringify(content);
      if (initial || encoded !== lastPayload) await send(currentSocket, content);
      if (disposed || !guestReady || socket !== currentSocket || currentGeneration !== generation) return;
      if (deferred) deferredFiles = value.revision;
      else acknowledgedRevision = value.revision;
      lastPayload = encoded;
      undelivered = false;
      setActive(true);
      errorShown = false;
      failures = 0;
    } catch {
      if (disposed || socket !== currentSocket || session !== sessionGeneration) return;
      warn();
      setActive(false);
      revision = undefined; lastPayload = ""; undelivered = true;
      currentSocket.close();
      throw new Error("Clipboard synchronization failed");
    } finally { releaseFiles(); }
  };
  const poll = (initial = false, explicit = false) => {
    if (!polling) {
      const current = readHost(initial, explicit).finally(() => { if (polling === current) polling = undefined; });
      polling = current;
    }
    return polling;
  };
  const receive = (value) => {
    if (value.hello) {
      const hello = value.hello;
      const supported = hello.version === 1 && ["linux", "windows", "darwin"].includes(hello.os) &&
        typeof hello.session === "string" && hello.session.length > 0 &&
        ["text", "png", "files"].every(format => hello.formats?.includes(format));
      const previouslyReady = guestReady;
      if (previouslyReady && (guestSession !== hello.session || !supported || !hello.available)) invalidateSession();
      guestSession = hello.session;
      guestReady = supported && hello.available === true;
      if (!guestReady) setActive(false);
      if (guestReady && (!previouslyReady || revision === undefined)) void poll(true).catch(warn);
      return;
    }
    if (value.ack) {
      acknowledgements.get(value.ack)?.resolve(); acknowledgements.delete(value.ack); return;
    }
    if (value.error) { warn(); socket?.close(); return; }
    const content = payload(value), sequence = ++generation, currentSocket = socket, session = sessionGeneration;
    if (!content) return;
    const releaseFiles = retainFiles(content);
    writes = writes.then(async () => {
      if (disposed || !guestReady || socket !== currentSocket || sequence !== generation) return;
      const current = await native("clipboardRevision");
      if (disposed || !guestReady || socket !== currentSocket || sequence !== generation) return;
      if (revision === undefined || current !== revision) {
        // A newer local copy wins over an update that was already in transit.
        void poll().catch(warn);
        return;
      }
      if (JSON.stringify(content) === lastPayload) return;
      const result = await writeHostClipboard(native, { ...content, revision }, {
        current: () => !disposed && guestReady && socket === currentSocket && session === sessionGeneration && sequence === generation,
      });
      if (disposed || socket !== currentSocket || session !== sessionGeneration || result.busy) return;
      if (result.superseded) { void poll().catch(warn); return; }
      revision = result.revision;
      acknowledgedRevision = result.revision;
      lastPayload = JSON.stringify(content);
      onStatus(content.files ? "文件已复制到本机，可在本机粘贴" : "已复制到本机");
    }).catch(() => {
      if (session === sessionGeneration) warn();
    }).finally(releaseFiles);
  };
  const startTimer = () => {
    if (disposed || timer !== undefined || !visible || socket?.readyState !== 1) return;
    timer = setInterval(() => void poll().catch(warn), interval);
  };
  const stopTimer = () => {
    if (timer !== undefined) { clearInterval(timer); timer = undefined; }
  };
  const open = () => {
    if (disposed) return;
    revision = undefined; deferredFiles = undefined; lastPayload = ""; guestReady = false;
    socket = connect();
    const connection = socket;
    socket.onopen = () => {
      if (disposed || socket !== connection) return;
      startTimer();
    };
    socket.onmessage = event => {
      if (disposed || socket !== connection) return;
      try { receive(JSON.parse(event.data)); } catch { /* Invalid transport data is not a clipboard change. */ }
    };
    socket.onclose = () => {
      if (disposed || socket !== connection) return;
      invalidateSession(); stopTimer();
      retry = schedule(open, clipboardReconnectDelay(failures++));
    };
    socket.onerror = () => { /* onclose owns reconnects. */ };
  };
  open();
  return { poll, setVisible(next) {
    visible = Boolean(next);
    if (visible) {
      startTimer();
      if (!disposed && guestReady && socket?.readyState === 1) void poll().catch(warn);
    } else {
      stopTimer(); cancelBusyRetry();
    }
  }, async sync() {
    const signal = sessionController.signal;
    requireSession(signal);
    for (let round = 0; ; round++) {
      if (round >= clipboardSyncRounds) throw new Error("本机剪贴板正被其他程序占用或持续变化，请稍后重新粘贴。");
      const result = await waitForSession(poll(false, true), signal);
      if (result === "busy") {
        await waitForSession(new Promise(resolve => setTimeout(resolve, clipboardBusyRetryDelay)), signal);
        continue;
      }
      const pendingWrites = writes;
      await waitForSession(pendingWrites, signal);
      const sequence = generation;
      const current = await waitForSession(native("clipboardRevision"), signal);
      requireSession(signal);
      if (typeof current !== "number") throw new Error("无法确认当前剪贴板版本，请重新粘贴。");
      if (current === acknowledgedRevision && sequence === generation && pendingWrites === writes) return;
    }
  }, dispose() {
    disposed = true; invalidateSession(); stopTimer(); clearTimeout(retry); cancelBusyRetry();
    socket?.close();
  } };
}
