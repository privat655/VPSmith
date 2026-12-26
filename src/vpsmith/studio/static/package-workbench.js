// The package workbench: the CodeMirror editor, the file history and a file tree with a width that the user can change.
// The block keeps the `const` and `let` names of this script out of the global scope.
{
  const bench = document.getElementById("package-workbench");
  const form = document.getElementById("editor-form"), status = document.getElementById("editor-status"), discard = document.getElementById("discard-edit"), save = document.getElementById("save-edit");
  const historyToggle = document.getElementById("history-toggle"), historyPanel = document.getElementById("history-panel"), historySelect = document.getElementById("history-select"), compare = document.getElementById("compare-revision");
  const editorPane = document.getElementById("editor-pane"), revisionPane = document.getElementById("revision-pane"), diffTarget = document.getElementById("file-diff"), deleteForm = document.getElementById("delete-file-form");
  const releasePlan = document.getElementById("release-plan"), releaseForm = document.getElementById("release-form"), syncForm = document.getElementById("sync-form"), splitter = document.getElementById("workbench-splitter");
  const mobile = window.matchMedia("(max-width:56rem)"), desktop = window.matchMedia("(min-width:56.01rem)");
  const storageKey = "vpsmith.workbench.treeWidth", keySteps = { ArrowLeft: -16, ArrowRight: 16, Home: -Infinity, End: Infinity };
  const minTreeWidth = 180, minEditorWidth = 480, splitterWidth = 9; // in px, as in `studio.css`
  let cm, currentFile, savedContent, dirty = false, allowUnload = false, fileRequest = 0, modules = null;
  let historyRequest = 0, historyFile = "", compared = null, rawDiff = "";
  let files, treeWidth = 240, drag = null;

  const fileUrl = (path, params = {}) => {
    const encoded = path.split("/").map(encodeURIComponent).join("/"), query = new URLSearchParams(params).toString();
    return `/editor/${encodeURIComponent(bench.dataset.packageId)}/${encoded}${query ? `?${query}` : ""}`;
  };
  const getJson = async (url, options) => {
    const response = await fetch(url, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw Object.assign(new Error(data.error || _("Die Anfrage ist fehlgeschlagen.")), { behind: Boolean(data.behind), saved: Boolean(data.saved) });
    return data;
  };
  const setStatus = (message, kind = "") => { status.className = kind; status.textContent = message; };
  const refreshLater = () => requestAnimationFrame(() => cm.refresh());
  const submitForm = () => form.requestSubmit();
  const syncDirty = () => {
    dirty = cm.getValue() !== savedContent;
    discard.disabled = !dirty;
    if (releasePlan) releasePlan.textContent = dirty ? _("Speichern und ansehen") : _("Änderung ansehen");
    if (syncForm && dirty) syncForm.hidden = true;
  };
  const showEditor = () => { editorPane.hidden = false; revisionPane.hidden = true; refreshLater(); };
  const resetHistory = () => {
    historyRequest++; historyFile = ""; compared = null; rawDiff = "";
    historyPanel.hidden = true; historySelect.replaceChildren(); historySelect.disabled = compare.disabled = true;
    showEditor();
  };
  const updateControls = link => {
    document.getElementById("editor-file").textContent = currentFile || _("Datei auswählen");
    form.action = currentFile ? fileUrl(currentFile) : "";
    save.disabled = historyToggle.disabled = !currentFile;
    deleteForm.hidden = !currentFile || link?.dataset.deletable !== "1";
    document.getElementById("delete-file-path").value = currentFile || "";
    if (syncForm) { syncForm.hidden = true; syncForm.elements.file.value = currentFile || ""; }
  };
  const revisionLabel = item => {
    const date = new Date(item.committed_at);
    const when = Number.isNaN(date.valueOf()) ? item.committed_at : date.toLocaleString(document.documentElement.lang);
    return `${when} · ${item.commit.slice(0, 12)} · ${item.subject}`;
  };
  const renderDiff = () => {
    diffTarget.innerHTML = rawDiff.trim()
      ? Diff2Html.html(rawDiff, { drawFileList: false, matching: "lines", outputFormat: mobile.matches ? "line-by-line" : "side-by-side", colorScheme: "auto" })
      : `<p>${_("Keine Änderung.")}</p>`;
  };

  const warnBeforeUnload = event => {
    if (dirty && !allowUnload) { event.preventDefault(); event.returnValue = ""; }
  };
  const discardChanges = () => { cm.setValue(savedContent); showEditor(); syncDirty(); setStatus(""); };
  const showFile = (link, path, content) => {
    savedContent = content; currentFile = path; cm.setValue(content);
    document.querySelectorAll(".file-link").forEach(item => item.classList.toggle("active", item === link));
    updateControls(link); resetHistory(); syncDirty(); setStatus("");
  };
  const openFile = async (event, link) => {
    event.preventDefault();
    if (dirty && !confirm(_("Ungespeicherte Änderungen verwerfen?"))) return;
    const path = link.dataset.path, initial = cm.getValue(), requestId = ++fileRequest;
    try {
      const data = await getJson(fileUrl(path, { format: "json" }));
      if (requestId !== fileRequest) return;
      if (cm.getValue() !== initial) setStatus(_("Nicht gewechselt, weil du inzwischen weitergeschrieben hast."), "warn");
      else showFile(link, path, data.content);
    } catch (error) {
      if (requestId === fileRequest) setStatus(error.message, "danger");
    }
  };

  const savedMessage = data => {
    if (data.unchanged) return _("Keine Änderung.");
    return data.pushed ? _("Gespeichert und gepusht, Commit {commit}.", data) : _("Gespeichert, Commit {commit}.", data);
  };
  const saveErrorMessage = error => {
    if (error.behind) return error.message;
    if (!error.saved) return _("Nicht gespeichert: {error}", { error: error.message });
    return _("Gespeichert, aber ohne Commit: {error}", { error: error.message });
  };
  const showSaved = (submitted, data) => {
    savedContent = submitted; resetHistory(); syncDirty();
    setStatus(savedMessage(data), data.unchanged ? "" : "ok");
  };
  const showSaveError = (submitted, error) => {
    resetHistory();
    setStatus(saveErrorMessage(error), error.behind ? "warn" : "danger");
    if (syncForm && error.behind) { savedContent = submitted; syncDirty(); syncForm.hidden = false; } else syncDirty();
  };
  // True if the content of the editor is saved.
  const saveFile = async () => {
    if (!currentFile) return false;
    const file = currentFile, submitted = cm.getValue(), body = new FormData(form);
    body.set("content", submitted); body.set("format", "json"); save.disabled = true;
    try {
      const data = await getJson(fileUrl(file), { method: "POST", body });
      if (currentFile === file) showSaved(submitted, data);
      return !dirty;
    } catch (error) {
      if (currentFile === file) showSaveError(submitted, error);
      return false;
    } finally {
      save.disabled = !currentFile;
    }
  };

  const openReview = async event => {
    if (!dirty) return;
    event.preventDefault();
    if (await saveFile()) releaseForm.submit();
  };

  const showHistory = (file, data, historyStatus) => {
    historyFile = file; historySelect.replaceChildren();
    const [latest, ...earlier] = data.history;
    document.getElementById("history-current").textContent = latest ? _("Gespeichert: {commit}", { commit: revisionLabel(latest) }) : "";
    earlier.forEach(item => historySelect.add(new Option(revisionLabel(item), item.commit)));
    historySelect.disabled = compare.disabled = !earlier.length;
    historyStatus.textContent = earlier.length ? "" : _("Noch kein früherer Stand.");
  };
  const loadHistory = async file => {
    const requestId = ++historyRequest, historyStatus = document.getElementById("history-status");
    try {
      const data = await getJson(fileUrl(file, { format: "json", history: "1" }));
      if (requestId !== historyRequest || file !== currentFile) return;
      showHistory(file, data, historyStatus);
    } catch (error) {
      historyStatus.textContent = error.message;
    }
    refreshLater();
  };
  const toggleHistory = () => {
    if (!currentFile) return;
    historyPanel.hidden = !historyPanel.hidden;
    refreshLater();
    if (!historyPanel.hidden && historyFile !== currentFile) loadHistory(currentFile);
  };
  const showRevision = (file, data) => {
    compared = { file, commit: data.commit, content: data.content }; rawDiff = data.diff;
    document.getElementById("revision-title").textContent = `${data.commit} → ${data.head}`;
    renderDiff(); editorPane.hidden = true; revisionPane.hidden = false;
  };
  const compareRevision = async () => {
    const file = currentFile, commit = historySelect.value, requestId = ++historyRequest;
    if (!file || !commit) return;
    try {
      const data = await getJson(fileUrl(file, { format: "json", revision: commit }));
      if (requestId !== historyRequest || file !== currentFile) return;
      showRevision(file, data);
    } catch (error) {
      document.getElementById("history-status").textContent = error.message;
    }
  };
  const restoreRevision = () => {
    if (!compared || compared.file !== currentFile) return;
    if (dirty && !confirm(_("Ungespeicherte Änderungen verwerfen?"))) return;
    cm.setValue(compared.content); showEditor(); syncDirty();
    setStatus(_("Übernommen, aber noch nicht gespeichert."), "warn");
  };
  const confirmDelete = event => {
    const loss = dirty ? ` ${_("Ungespeicherte Änderungen gehen verloren.")}` : "";
    if (!confirm(_("{file} löschen?", { file: currentFile }) + loss)) event.preventDefault(); else allowUnload = true;
  };
  const relayout = () => { if (!revisionPane.hidden) renderDiff(); cm.refresh(); };

  const setTreeWidth = (value, store = false) => {
    if (!desktop.matches) return;
    const maximum = Math.max(minTreeWidth, bench.clientWidth - minEditorWidth - splitterWidth);
    treeWidth = Math.max(minTreeWidth, Math.min(value, maximum));
    bench.style.setProperty("--tree-width", `${treeWidth}px`);
    splitter.setAttribute("aria-valuenow", Math.round(treeWidth));
    splitter.setAttribute("aria-valuemax", Math.round(maximum));
    refreshLater();
    if (store) try { localStorage.setItem(storageKey, String(Math.round(treeWidth))); } catch {}
  };
  const startResize = event => {
    if (!desktop.matches) return;
    drag = { x: event.clientX, width: files.getBoundingClientRect().width };
    splitter.setPointerCapture(event.pointerId);
    document.body.classList.add("resizing");
  };
  const moveResize = event => { if (drag) setTreeWidth(drag.width + event.clientX - drag.x); };
  const endResize = () => {
    if (!drag) return;
    drag = null;
    document.body.classList.remove("resizing");
    setTreeWidth(treeWidth, true);
  };
  const resizeByKey = event => {
    const change = keySteps[event.key];
    if (change === undefined) return;
    event.preventDefault();
    setTreeWidth(Number.isFinite(change) ? treeWidth + change : change < 0 ? minTreeWidth : bench.clientWidth, true);
  };
  const fitWindow = () => { if (desktop.matches) setTreeWidth(treeWidth); else cm.refresh(); };
  const startSplitter = () => {
    files = bench.querySelector(".workbench-files");
    try { treeWidth = Number(localStorage.getItem(storageKey)) || treeWidth; } catch {}
    setTreeWidth(treeWidth);
    splitter.addEventListener("pointerdown", startResize);
    splitter.addEventListener("pointermove", moveResize);
    splitter.addEventListener("pointerup", endResize);
    splitter.addEventListener("pointercancel", endResize);
    splitter.addEventListener("keydown", resizeByKey);
    window.addEventListener("resize", fitWindow);
  };

  const moduleOptions = async name => {
    const data = await (await fetch("/editor/ansible-doc?module=" + encodeURIComponent(name))).json();
    const doc = data[name]?.doc || Object.values(data)[0]?.doc;
    return Object.keys(doc?.options || {});
  };
  const complete = async cmInstance => {
    const cursor = cmInstance.getCursor(), line = cmInstance.getLine(cursor.line), token = cmInstance.getTokenAt(cursor), word = token.string.trim();
    if (!modules) modules = (await (await fetch("/editor/ansible-doc")).json()).modules;
    const match = line.match(/^\s*([A-Za-z0-9_.]+):\s*$/), list = match ? await moduleOptions(match[1]) : modules;
    cmInstance.showHint({ hint: () => ({ from: CodeMirror.Pos(cursor.line, token.start), to: CodeMirror.Pos(cursor.line, token.end), list: list.filter(item => item.includes(word)).slice(0, 100) }) });
  };

  const startWorkbench = () => {
    currentFile = bench.dataset.file;
    cm = CodeMirror.fromTextArea(document.getElementById("source"), { mode: "yaml", lineNumbers: true, lineWrapping: true, indentUnit: 2, screenReaderLabel: _("Inhalt der Datei"), extraKeys: { "Ctrl-Space": complete, "Ctrl-S": submitForm, "Cmd-S": submitForm } });
    savedContent = cm.getValue();
    cm.on("change", syncDirty);
    window.addEventListener("beforeunload", warnBeforeUnload);
    discard.addEventListener("click", discardChanges);
    document.querySelectorAll(".file-link").forEach(link => link.addEventListener("click", event => openFile(event, link)));
    form.addEventListener("submit", event => { event.preventDefault(); saveFile(); });
    if (releaseForm) releaseForm.addEventListener("submit", openReview);
    historyToggle.addEventListener("click", toggleHistory);
    document.getElementById("history-close").addEventListener("click", () => { historyPanel.hidden = true; });
    compare.addEventListener("click", compareRevision);
    document.getElementById("close-revision").addEventListener("click", showEditor);
    document.getElementById("restore-revision").addEventListener("click", restoreRevision);
    deleteForm.addEventListener("submit", confirmDelete);
    mobile.addEventListener("change", relayout);
    startSplitter();
    updateControls(document.querySelector(".file-link.active"));
  };
  if (bench && typeof CodeMirror !== "undefined") startWorkbench();
}
