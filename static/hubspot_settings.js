(() => {
  const pipeline = document.getElementById("hubspot-pipeline");
  const stage = document.getElementById("hubspot-stage");
  const groups = Array.from(stage.querySelectorAll("optgroup"));
  const initialPipeline = pipeline.value;
  const initialStage = stage.value;
  const prompt = stage.options[0];
  const save = pipeline.form.querySelector('button[type="submit"]');

  function showStages(value) {
    const group = groups.find(group => group.dataset.pipeline === pipeline.value);
    stage.replaceChildren(prompt);
    if (group) stage.append(group);
    stage.value = value;
    stage.disabled = !group || !group.children.length;
    save.disabled = stage.disabled;
    prompt.textContent = !pipeline.value ? "Select a pipeline first"
      : stage.disabled ? "No stages available" : "Select a stage";
  }

  showStages(initialStage);
  pipeline.addEventListener("change", () => {
    showStages(pipeline.value === initialPipeline ? initialStage : "");
  });
})();
