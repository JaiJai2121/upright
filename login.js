"use strict";
const form = document.querySelector("#signin");
const fields = form.elements;
const problem = document.querySelector("#error");
function update() {
  const owner = fields.role.value === "owner";
  fields.nickname.disabled = document.querySelector("#guestName").hidden = owner;
  document.querySelector("#passLabel").textContent = owner ? "Owner password" : "Guest password";
  problem.hidden = true;
}
form.addEventListener("change", e => {
  if (e.target.name === "role") { fields.password.value = ""; update(); }
});
update();
form.addEventListener("submit", async e => {
  e.preventDefault();
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    const response = await fetch("/api/login", {method:"POST",headers:{"Content-Type":"application/json","X-Upright":"1"},
      body:JSON.stringify({role:fields.role.value,name:fields.nickname.value.trim(),password:fields.password.value})});
    if (!response.ok) throw new Error((await response.json()).error || "Try signing in again.");
    location.replace("/");
  } catch(err) {
    problem.textContent = err.message;
    problem.hidden = false;
    button.disabled = false;
  }
});
