// Small progressive enhancements shared by all Studio pages; every page works without them.
// The block keeps the `const` and `let` names of this script out of the global scope.
{
  // Copy buttons: data-copy names the element whose text is copied.
  document.querySelectorAll("[data-copy]").forEach(button => button.addEventListener("click", async () => {
    const label = button.textContent;
    try { await navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent); button.textContent = _("Kopiert"); }
    catch { button.textContent = _("Kopieren nicht möglich"); }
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

  // The end of an output is the part that matters.
  document.querySelectorAll("[data-at-end]").forEach(output => { output.scrollTop = output.scrollHeight; });

  // The filter of the history applies at once.
  document.querySelectorAll("form[data-autosubmit] select").forEach(select => {
    select.form.querySelector("button").hidden = true;
    select.addEventListener("change", () => select.form.requestSubmit());
  });

  // A review confirms only the values that it shows: changed values need a new review first.
  const reviewValues = document.querySelector("[data-review-values]");
  if (reviewValues) reviewValues.addEventListener("input", () => {
    const confirmReview = document.querySelector("[data-review-confirm]");
    confirmReview.disabled = true;
    confirmReview.title = _("Übernimm zuerst die geänderten Werte.");
  });

  // While a target operation runs, POST actions are locked; reading (GET forms, links) stays possible.
  if (document.body.classList.contains("busy")) {
    document.querySelectorAll('form[method="post"]:not([data-busy-ok]) :is(button,input:not([type="hidden"]),select,textarea)').forEach(control => {
      control.disabled = true;
      control.title = _("Gesperrt, solange ein Vorgang läuft.");
    });
  }

  // Diff review: render each file of a unified diff into its own collapsible section.
  const storageKey = "vpsmith.diff.layout", largeFileLines = 200, openFiles = 5;
  const diffLayout = narrow => narrow.matches ? "line-by-line" : (localStorage.getItem(storageKey) || "side-by-side");
  const fileName = file => (file.isDeleted ? file.oldName : file.newName).replace(/^packages[/][^/]+[/]/, "");
  const fileKind = file => file.isNew ? _("neu") : file.isDeleted ? _("gelöscht") : file.isRename ? _("umbenannt") : "";
  const lineCounts = file => `<span class="added">+${file.addedLines}</span> <span class="deleted">−${file.deletedLines}</span>`;
  const renderAgain = sections => sections.forEach(section => { if (section.content.childElementCount) section.render(); });
  const fileSection = (file, narrow, many) => {
    const details = document.createElement("details"), head = document.createElement("summary"), content = document.createElement("div");
    details.className = "diff-file"; content.className = "diff-body";
    details.open = !many && file.addedLines + file.deletedLines <= largeFileLines;
    head.innerHTML = `<strong></strong> <span>${fileKind(file)}</span> ${lineCounts(file)}`;
    head.querySelector("strong").textContent = fileName(file);
    const render = () => { content.innerHTML = Diff2Html.html([file], { drawFileList: false, matching: "lines", outputFormat: diffLayout(narrow), colorScheme: "auto" }); };
    details.addEventListener("toggle", () => { if (details.open && !content.childElementCount) render(); });
    if (details.open) render();
    details.append(head, content);
    return { details, render, content };
  };
  const bindControls = (review, sections, narrow) => {
    const all = review.querySelector("[data-diff-all]"), toggle = review.querySelector("[data-diff-layout]");
    const updateToggle = () => { toggle.hidden = narrow.matches; };
    updateToggle();
    all.hidden = sections.every(section => section.details.open);
    all.addEventListener("click", () => { sections.forEach(section => { section.details.open = true; }); all.hidden = true; });
    toggle.addEventListener("click", () => {
      localStorage.setItem(storageKey, diffLayout(narrow) === "side-by-side" ? "line-by-line" : "side-by-side");
      renderAgain(sections);
    });
    narrow.addEventListener("change", () => { updateToggle(); renderAgain(sections); });
  };
  const enhanceDiffReview = review => {
    const files = Diff2Html.parse(review.querySelector("textarea.raw-diff").value), body = review.querySelector(".diff-body-list");
    const narrow = window.matchMedia("(max-width:56rem)");
    const sections = files.map(file => {
      const section = fileSection(file, narrow, files.length > openFiles);
      body.append(section.details);
      return section;
    });
    const count = files.length;
    review.querySelector("[data-diff-summary]").textContent = count === 1 ? _("1 Datei geändert") : _("{count} Dateien geändert", { count });
    bindControls(review, sections, narrow);
  };
  const review = document.querySelector("[data-diff-review]");
  if (review && typeof Diff2Html !== "undefined") enhanceDiffReview(review);
}
