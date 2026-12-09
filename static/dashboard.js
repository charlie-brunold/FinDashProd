const reviewForm = document.querySelector("#review-form");
const source = document.querySelector("#source");
const workbook = document.querySelector("#workbook");
const statusMessage = document.querySelector("#request-status");

// use the selected workbook instead of the demo when the analyst chooses a file
workbook.addEventListener("change", () => {
  if (workbook.files.length > 0) {
    source.value = "upload";
  }
});

// keep the file picker in place so later questions use the same file
reviewForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (reviewForm.getAttribute("aria-busy") === "true") {
    return;
  }

  const button = event.submitter;
  const body = new FormData(reviewForm, button);
  // send a workbook only when the analyst selects it as the data source
  if (body.get("source") !== "upload") {
    body.delete("workbook");
  }
  const action = body.get("action");
  reviewForm.setAttribute("aria-busy", "true");
  statusMessage.hidden = false;
  statusMessage.textContent = "Working on the selected workbook…";

  try {
    // use the same server response as a regular form submission
    const endpoint = reviewForm.getAttribute("action") || window.location.pathname;
    const response = await fetch(endpoint, { method: "POST", body });
    const documentHtml = new DOMParser().parseFromString(await response.text(), "text/html");
    const results = documentHtml.querySelector("#results");
    if (!results) {
      throw new Error("The response did not contain the review.");
    }

    document.querySelector("#results").replaceWith(results);
    statusMessage.hidden = true;
    // return the analyst to the answer even on a narrow screen
    if (action === "ask") {
      results.querySelector(".answer")?.focus();
    }
  } catch {
    statusMessage.textContent = "FinDash could not update the review. Try again.";
  } finally {
    reviewForm.removeAttribute("aria-busy");
  }
});
