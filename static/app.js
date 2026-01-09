document.addEventListener("DOMContentLoaded", () => {
  const form = document.getElementById("crawlForm");

  const alertBox = document.getElementById("alert");
  const loading = document.getElementById("loading");
  const done = document.getElementById("done");

  const crawlBtn = document.getElementById("crawlBtn");
  const downloadBtn = document.getElementById("downloadBtn");

  function showError(msg) {
    alertBox.textContent = msg;
    alertBox.style.display = "block";
  }

  function clearError() {
    alertBox.textContent = "";
    alertBox.style.display = "none";
  }

  function setCrawling(isCrawling) {
    loading.hidden = !isCrawling;
    crawlBtn.disabled = isCrawling;
    crawlBtn.textContent = isCrawling ? "Crawling..." : "Start Crawl";
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    clearError();

    // Reset UI
    downloadBtn.style.display = "none";
    downloadBtn.href = "#";
    done.hidden = true;
    done.textContent = "";

    setCrawling(true);

    try {
      const fd = new FormData(form);

      const res = await fetch("/crawl", {
        method: "POST",
        body: fd
      });

      const data = await res.json();

      if (!res.ok || !data.ok) {
        throw new Error(data.error || "Crawl failed.");
      }

      // Show "done" info + reveal download button
      done.hidden = false;
      done.textContent = `Done! Crawled ${data.pages_crawled} pages and found ${data.urls_found} URLs.`;

      downloadBtn.href = data.download_url;
      downloadBtn.style.display = "inline-block";

    } catch (err) {
      showError(err.message || "Something went wrong.");
    } finally {
      setCrawling(false);
    }
  });
});
