(() => {
  const contents = document.querySelectorAll("[data-proposal-content]");
  const narrow = window.matchMedia("(max-width: 720px)");

  function showContentsForViewport() {
    for (const content of contents) {
      content.open = !narrow.matches || content.contains(document.activeElement);
    }
  }

  showContentsForViewport();
  narrow.addEventListener("change", showContentsForViewport);
})();
