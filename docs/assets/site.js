const choices = document.querySelector(".choices");
const stages = [...document.querySelectorAll(".stage")];
const buttons = [...choices.querySelectorAll("button")];

function selectStage(index, updateUrl = false) {
  buttons.forEach((button, i) => {
    button.setAttribute("aria-selected", String(i === index));
    button.tabIndex = i === index ? 0 : -1;
    stages[i].hidden = i !== index;
  });
  if (updateUrl) history.replaceState(null, "", "#" + stages[index].id);
}

function readStage() {
  const index = stages.findIndex(stage => location.hash === "#" + stage.id);
  selectStage(index < 0 ? 1 : index);
}

buttons.forEach((button, i) => {
  stages[i].setAttribute("role", "tabpanel");
  stages[i].setAttribute("aria-labelledby", button.id);
  stages[i].tabIndex = 0;
  button.addEventListener("click", () => selectStage(i, true));
  button.addEventListener("keydown", event => {
    const last = buttons.length - 1;
    const next = { ArrowLeft: i === 0 ? last : i - 1, ArrowRight: i === last ? 0 : i + 1, Home: 0, End: last };
    if (!Object.hasOwn(next, event.key)) return;
    event.preventDefault();
    buttons[next[event.key]].focus();
    selectStage(next[event.key], true);
  });
});
readStage();
window.addEventListener("hashchange", readStage);
choices.hidden = false;

const stars = document.querySelectorAll(".file button");
stars.forEach(star => {
  star.hidden = false;
  star.addEventListener("click", () => {
    const watched = star.getAttribute("aria-pressed") !== "true";
    star.setAttribute("aria-pressed", String(watched));
    star.textContent = watched ? "★" : "☆";
    const count = document.querySelectorAll('.file [aria-pressed="true"]').length;
    document.querySelector(".ledger [role=status]").textContent = count + " watched";
  });
});

const copy = document.querySelector("#copy");
copy.hidden = false;
copy.addEventListener("click", async () => {
  const code = document.querySelector(".terminal code");
  const status = document.querySelector(".terminal [role=status]");
  try {
    await navigator.clipboard.writeText(code.textContent);
    status.textContent = "✓ Commands copied.";
  } catch {
    window.getSelection().selectAllChildren(code);
    status.textContent = "Commands selected. Use your device’s Copy command.";
  }
});


// Wide screens show every capability at once; narrow ones keep the first open to stay short.
if (matchMedia("(min-width: 801px)").matches) {
  document.querySelectorAll("#features details").forEach(item => { item.open = true; });
}
