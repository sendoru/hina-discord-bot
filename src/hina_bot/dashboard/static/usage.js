(() => {
  const period = document.querySelector("#usage-period");
  const dates = document.querySelector("[data-usage-custom-dates]");
  if (period && dates) {
    const showCustomDates = () => {
      dates.hidden = period.value !== "custom";
    };
    period.addEventListener("change", showCustomDates);
    showCustomDates();
  }

  const values = document.querySelector("#usage-daily-values");
  if (!values) return;
  const showValues = () => {
    if (location.hash === "#usage-daily-values") values.open = true;
  };
  for (const link of document.querySelectorAll('a[href="#usage-daily-values"]')) {
    link.addEventListener("click", () => { values.open = true; });
  }
  window.addEventListener("hashchange", showValues);
  showValues();
})();
