// Small progressive enhancements shared by all Studio pages; every page works without them.
// The block keeps the `const` and `let` names of this script out of the global scope.
{
  // Copy buttons: data-copy names the element whose text is copied.
  document.querySelectorAll("[data-copy]").forEach(button => button.addEventListener("click", async () => {
    const label = button.textContent;
    try { await navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent); button.textContent = "Kopiert"; }
    catch (_) { button.textContent = "Kopieren nicht möglich"; }
    setTimeout(() => { button.textContent = label; }, 1500);
  }));

  // Confirmations for actions with a visible effect on the target (data-confirm on the form).
  document.querySelectorAll("form[data-confirm]").forEach(form => form.addEventListener("submit", event => {
    if (!confirm(form.dataset.confirm)) event.preventDefault();
  }));

  // Download forms stay on the page; announce that the download started.
  document.querySelectorAll("form[data-download-note]").forEach(form => form.addEventListener("submit", () => {
    form.querySelector('[role="status"]').textContent = form.dataset.downloadNote;
  }));

  // While a target operation runs, POST actions are locked; reading (GET forms, links) stays possible.
  if (document.body.classList.contains("busy")) {
    document.querySelectorAll('form[method="post"]:not([data-busy-ok]) :is(button,input:not([type="hidden"]),select,textarea)').forEach(control => {
      control.disabled = true;
      control.title = "Gesperrt, solange eine Zieloperation läuft.";
    });
  }

  // Diff review: render each file of a unified diff into its own collapsible section.
  const storageKey = "vpsmith.diff.layout", largeFileLines = 200;
  const diffLayout = narrow => narrow.matches ? "line-by-line" : (localStorage.getItem(storageKey) || "side-by-side");
  const fileName = file => (file.isDeleted ? file.oldName : file.newName).replace(/^packages[/][^/]+[/]/, "");
  const fileKind = file => file.isNew ? "neu" : file.isDeleted ? "gelöscht" : file.isRename ? "umbenannt" : "geändert";
  const lineCounts = file => `<span class="added">+${file.addedLines}</span> <span class="deleted">−${file.deletedLines}</span>`;
  const renderAgain = sections => sections.forEach(section => { if (section.content.childElementCount) section.render(); });
  const fileSection = (file, index, narrow) => {
    const details = document.createElement("details"), head = document.createElement("summary"), content = document.createElement("div");
    details.className = "diff-file"; details.id = `diff-file-${index}`; content.className = "diff-body";
    const big = file.addedLines + file.deletedLines > largeFileLines;
    details.open = !big;
    head.innerHTML = `<strong></strong> <span class="tag">${fileKind(file)}</span> ${lineCounts(file)}${big ? ' <small>groß – eingeklappt</small>' : ""}`;
    head.querySelector("strong").textContent = fileName(file);
    const render = () => { content.innerHTML = Diff2Html.html([file], { drawFileList: false, matching: "lines", outputFormat: diffLayout(narrow) }); };
    details.addEventListener("toggle", () => { if (details.open && !content.childElementCount) render(); });
    if (details.open) render();
    details.append(head, content);
    return { details, render, content, big };
  };
  const fileItem = (file, details) => {
    const item = document.createElement("li"), link = document.createElement("a"), counts = document.createElement("span");
    link.href = `#${details.id}`; link.textContent = fileName(file);
    link.addEventListener("click", () => { details.open = true; });
    counts.innerHTML = lineCounts(file);
    item.append(link, counts);
    return item;
  };
  const summaryText = (files, sections) => {
    const added = files.reduce((sum, file) => sum + file.addedLines, 0);
    const deleted = files.reduce((sum, file) => sum + file.deletedLines, 0);
    const collapsed = sections.filter(section => section.big).length;
    return `${files.length} Datei(en) · +${added} −${deleted} Zeilen${collapsed ? ` · ${collapsed} große Datei(en) eingeklappt` : ""}`;
  };
  const bindControls = (review, sections, narrow) => {
    const empty = !sections.length;
    review.querySelectorAll("[data-diff-all]").forEach(button => button.addEventListener("click", () => {
      sections.forEach(section => { section.details.open = button.dataset.diffAll === "open"; });
    }));
    const toggle = review.querySelector("[data-diff-layout]"), updateToggle = () => { toggle.hidden = narrow.matches || empty; };
    updateToggle();
    if (empty && !review.querySelector(".diff-bar .inline > :not([data-diff-all]):not([data-diff-layout])")) review.querySelector(".diff-bar .inline").hidden = true;
    toggle.addEventListener("click", () => {
      localStorage.setItem(storageKey, diffLayout(narrow) === "side-by-side" ? "line-by-line" : "side-by-side");
      renderAgain(sections);
    });
    narrow.addEventListener("change", () => { updateToggle(); renderAgain(sections); });
    review.querySelectorAll("[data-diff-all]").forEach(button => { button.hidden = empty; });
  };
  const enhanceDiffReview = review => {
    const raw = review.querySelector("textarea.raw-diff").value, list = review.querySelector(".diff-files"), body = review.querySelector(".diff-body-list");
    const summary = review.querySelector("[data-diff-summary]"), files = raw.trim() ? Diff2Html.parse(raw) : [];
    const narrow = window.matchMedia("(max-width:56rem)");
    const sections = files.map((file, index) => {
      const section = fileSection(file, index, narrow);
      body.append(section.details);
      list.append(fileItem(file, section.details));
      return section;
    });
    summary.textContent = files.length ? summaryText(files, sections) : review.dataset.empty;
    bindControls(review, sections, narrow);
  };
  const review = document.querySelector("[data-diff-review]");
  if (review && typeof Diff2Html !== "undefined") enhanceDiffReview(review);
}
