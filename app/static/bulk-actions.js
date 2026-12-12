document.addEventListener("change", (event) => {
  const form = document.getElementById("bulk-expense-form");
  if (!form) return;

  if (event.target.id === "select-all-expenses") {
    const checked = event.target.checked;
    form.querySelectorAll('input[name="expense_ids"]').forEach((input) => {
      input.checked = checked;
    });
    event.target.indeterminate = false;
    return;
  }

  if (event.target.matches('input[name="expense_ids"]')) {
    const selectAll = form.querySelector("#select-all-expenses");
    const checkboxes = [...form.querySelectorAll('input[name="expense_ids"]')];
    const selectedCount = checkboxes.filter((input) => input.checked).length;
    selectAll.checked = checkboxes.length > 0 && selectedCount === checkboxes.length;
    selectAll.indeterminate = selectedCount > 0 && selectedCount < checkboxes.length;
  }
});
