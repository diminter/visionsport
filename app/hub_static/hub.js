document.querySelectorAll("form[data-protected]").forEach((form) => {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) return;
    if (form.dataset.pending === "true") return;
    const fields = new FormData(form, event.submitter);
    const status = form.querySelector("[role=status]");
    form.dataset.pending = "true";
    form.setAttribute("aria-busy", "true");
    if (status) status.textContent = "Working…";
    window.dispatchEvent(new Event("hub-loading"));
    try {
      const result = await fetch(form.action, {
        method: "POST",
        headers: {"X-CSRF-Token": document.querySelector("meta[name=csrf]").content},
        body: fields,
        credentials: "same-origin"
      });
      if (result.redirected) {
        window.location.assign(result.url);
        return;
      }
      const page = await result.text();
      const parsed = new DOMParser().parseFromString(page, "text/html");
      const preview = parsed.querySelector("[data-preview-result]");
      if (preview) {
        const dialog = document.createElement("dialog");
        dialog.className = "preview-dialog";
        const close = document.createElement("button");
        close.textContent = "Return to draft";
        close.addEventListener("click", () => dialog.close());
        dialog.addEventListener("close", () => dialog.remove());
        preview.querySelector("#back-to-form")?.remove();
        dialog.append(close, preview);
        document.body.append(dialog);
        dialog.showModal();
        form.dataset.pending = "false";
        form.removeAttribute("aria-busy");
        document.documentElement.removeAttribute("data-loading");
        if (status) status.textContent = "";
        return;
      }
      document.open();
      document.write(page);
      document.close();
    } catch {
      form.dataset.pending = "false";
      form.removeAttribute("aria-busy");
      document.documentElement.removeAttribute("data-loading");
      if (status) status.textContent = "The response was unavailable. Check the current record before retrying.";
    }
  });
});
window.addEventListener("hub-loading", () => document.documentElement.setAttribute("data-loading", "true"));
document.querySelectorAll("[data-media-mode]").forEach((select) => {
  function showFields() {
    document.querySelectorAll("[data-for-mode]").forEach((item) => {
      item.hidden = item.dataset.forMode !== select.value;
    });
  }
  select.addEventListener("change", showFields);
  showFields();
});
