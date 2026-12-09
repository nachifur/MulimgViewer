(() => {
  const template = document.querySelector(".certificate-email");
  const quote = template?.querySelector("blockquote");
  const labels = document.querySelector(".certificate-email-labels");
  if (!quote || !labels) return;

  const [copyLabel, copiedLabel] = Array.from(labels.querySelectorAll("p"), p => p.textContent);
  const lines = Array.from(quote.querySelectorAll("p"), paragraph =>
    (paragraph.closest("li") ? "- " : "") + paragraph.textContent.trim()
  );
  const text = lines.join("\n");

  const output = document.createElement("pre");
  output.textContent = text;
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = copyLabel;
  const toolbar = document.createElement("div");
  toolbar.className = "certificate-email-toolbar";
  toolbar.append(button);
  quote.replaceWith(toolbar, output);

  let resetTimer;
  button.addEventListener("click", async () => {
    let copied = false;
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
    } catch {
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(output);
      selection.removeAllRanges();
      selection.addRange(range);
      copied = document.execCommand("copy");
      if (copied) selection.removeAllRanges();
    }

    if (copied) {
      button.textContent = copiedLabel;
      window.clearTimeout(resetTimer);
      resetTimer = window.setTimeout(() => { button.textContent = copyLabel; }, 2000);
    }
  });
})();
