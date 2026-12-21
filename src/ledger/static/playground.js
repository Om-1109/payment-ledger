// The playground's only script. Step 1: report whether a demo key is configured.
"use strict";

document.addEventListener("DOMContentLoaded", () => {
  const key = document.querySelector('meta[name="demo-api-key"]').content;
  document.getElementById("status").textContent = key
    ? "Ready."
    : "The demo is not configured on this server (DEMO_API_KEY is unset).";
});
