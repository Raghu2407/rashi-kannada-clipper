const apiKeyEl = document.getElementById("apiKey");
const langEl = document.getElementById("languageCode");
const uploadBox = document.getElementById("uploadBox");
const fileInput = document.getElementById("fileInput");
const browseBtn = document.getElementById("browseBtn");
const fileNameEl = document.getElementById("fileName");
const transcribeBtn = document.getElementById("transcribeBtn");
const mediaUrlInput = document.getElementById("mediaUrlInput");
const transcribeUrlBtn = document.getElementById("transcribeUrlBtn");
const statusMsg = document.getElementById("statusMsg");
const playerWrap = document.getElementById("playerWrap");
const mediaPlayer = document.getElementById("mediaPlayer");
const captionOverlay = document.getElementById("captionOverlay");
const startTimeEl = document.getElementById("startTime");
const endTimeEl = document.getElementById("endTime");
const burnSubtitlesEl = document.getElementById("burnSubtitles");
const highlightsBtn = document.getElementById("highlightsBtn");
const exportBtn = document.getElementById("exportBtn");
const exportResult = document.getElementById("exportResult");
const segmentsList = document.getElementById("segmentsList");
const highlightsList = document.getElementById("highlightsList");

apiKeyEl.value = localStorage.getItem("sarvam_api_key") || "";
apiKeyEl.addEventListener("input", () => localStorage.setItem("sarvam_api_key", apiKeyEl.value));

let selectedFile = null;
let currentJob = null;

function setStatus(msg, isError = false) {
  statusMsg.textContent = msg;
  statusMsg.className = isError ? "status error" : "status";
}

function setFile(file) {
  selectedFile = file;
  fileNameEl.textContent = file ? `${file.name} (${(file.size / 1024 / 1024).toFixed(2)} MB)` : "";
  transcribeBtn.disabled = !file;
}

browseBtn.addEventListener("click", () => fileInput.click());
fileInput.addEventListener("change", (e) => setFile(e.target.files[0]));
uploadBox.addEventListener("dragover", (e) => { e.preventDefault(); uploadBox.classList.add("dragover"); });
uploadBox.addEventListener("dragleave", () => uploadBox.classList.remove("dragover"));
uploadBox.addEventListener("drop", (e) => {
  e.preventDefault();
  uploadBox.classList.remove("dragover");
  if (e.dataTransfer.files[0]) setFile(e.dataTransfer.files[0]);
});

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
    document.querySelectorAll(".tab-content").forEach((c) => c.classList.remove("active"));
    tab.classList.add("active");
    document.getElementById(`${tab.dataset.tab}Tab`).classList.add("active");
  });
});

transcribeBtn.addEventListener("click", async () => {
  if (!selectedFile) return;
  transcribeBtn.disabled = true;
  setStatus("Uploading & transcribing with Sarvam STT (kn-IN)...");
  try {
    const fd = new FormData();
    fd.append("file", selectedFile);
    fd.append("api_key", apiKeyEl.value.trim());
    fd.append("language_code", langEl.value);

    const res = await fetch("/api/transcribe", { method: "POST", body: fd });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Transcription failed");

    currentJob = data;
    playerWrap.hidden = false;
    mediaPlayer.src = data.media_url;
    mediaPlayer.load();
    mediaPlayer.load();
    startTimeEl.value = 0;
    endTimeEl.value = Math.min(30, Math.round(data.duration || 15));
    renderSegments(data.segments || []);
    setStatus(`Transcribed ${(data.segments || []).length} segments.`);
  } catch (err) {
    setStatus(err.message, true);
  } finally {
    transcribeBtn.disabled = false;
  }
});

transcribeUrlBtn.addEventListener("click", async () => {
  const url = mediaUrlInput.value.trim();
  if (!url) return setStatus("Please paste a YouTube or Instagram URL.", true);
  transcribeUrlBtn.disabled = true;
  setStatus("Downloading from URL & transcribing with Sarvam STT...");
  try {
    const res = await fetch("/api/transcribe-url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url,
        api_key: apiKeyEl.value.trim(),
        language_code: langEl.value,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "URL transcription failed");

    currentJob = data;
    playerWrap.hidden = false;
    mediaPlayer.src = data.media_url;
    mediaPlayer.load();
    mediaPlayer.load();
    startTimeEl.value = 0;
    endTimeEl.value = Math.min(30, Math.round(data.duration || 15));
    renderSegments(data.segments || []);
    setStatus(`Transcribed ${(data.segments || []).length} segments from URL.`);
  } catch (err) {
    setStatus(err.message, true);
  } finally {
    transcribeUrlBtn.disabled = false;
  }
});

function renderSegments(segments) {
  if (!segments.length) {
    segmentsList.innerHTML = '<div class="empty">No speech segments detected.</div>';
    return;
  }
  segmentsList.innerHTML = segments
    .map(
      (s, i) => `
    <div class="seg-item">
      <div class="seg-top">
        <span>#${i + 1} • ${s.start.toFixed(2)}s – ${s.end.toFixed(2)}s</span>
        <div class="seg-actions">
          <button class="mini-btn" onclick="setRange(${s.start}, null)">Set Start</button>
          <button class="mini-btn" onclick="setRange(null, ${s.end})">Set End</button>
        </div>
      </div>
      <div class="seg-text" onclick="seekTo(${s.start})">${s.text}</div>
    </div>`
    )
    .join("");
}

mediaPlayer.addEventListener("timeupdate", () => {
  if (!currentJob?.segments?.length) {
    captionOverlay.hidden = true;
    return;
  }
  const t = mediaPlayer.currentTime;
  const active = currentJob.segments.find((s) => t >= s.start && t <= s.end);
  if (active) {
    captionOverlay.textContent = active.text;
    captionOverlay.hidden = false;
  } else {
    captionOverlay.hidden = true;
  }
});

window.seekTo = (sec) => {
  mediaPlayer.currentTime = sec;
  mediaPlayer.play();
};

window.setRange = (start, end) => {
  if (start !== null) startTimeEl.value = start.toFixed(2);
  if (end !== null) endTimeEl.value = end.toFixed(2);
};

highlightsBtn.addEventListener("click", async () => {
  if (!currentJob) return;
  highlightsBtn.disabled = true;
  setStatus("Analyzing Kannada transcript with Sarvam-M for highlights...");
  try {
    const res = await fetch("/api/highlights", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        api_key: apiKeyEl.value.trim(),
        transcript: currentJob.transcript,
        segments: currentJob.segments,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Highlight detection failed");

    const list = data.highlights || [];
    highlightsList.innerHTML = list.length
      ? list
          .map(
            (h) => `
        <div class="hl-item">
          <div class="seg-top">
            <span class="hl-title">${h.title}</span>
            <span>${h.start.toFixed(1)}s – ${h.end.toFixed(1)}s</span>
          </div>
          <div class="hl-hook">${h.hook}</div>
          <div class="seg-actions">
            <button class="mini-btn" onclick="seekTo(${h.start})">▶ Preview</button>
            <button class="mini-btn" onclick="setRange(${h.start}, ${h.end})">✂️ Use Range</button>
          </div>
        </div>`
          )
          .join("")
      : '<div class="empty">No highlights returned.</div>';
    document.querySelector('[data-tab="highlights"]').click();
    setStatus(`Found ${list.length} highlight suggestions.`);
  } catch (err) {
    setStatus(err.message, true);
  } finally {
    highlightsBtn.disabled = false;
  }
});

exportBtn.addEventListener("click", async () => {
  if (!currentJob) return;
  exportBtn.disabled = true;
  exportResult.hidden = true;
  setStatus("Exporting clip with ffmpeg...");
  try {
    const res = await fetch("/api/clip", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        filename: currentJob.filename,
        start: parseFloat(startTimeEl.value),
        end: parseFloat(endTimeEl.value),
        burn_subtitles: burnSubtitlesEl.checked,
        segments: currentJob.segments,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Export failed");

    exportResult.hidden = false;
    exportResult.innerHTML = `
      <strong>Clip ready!</strong>
      <a href="${data.clip_url}" download="${data.filename}">Download Clip</a>
      ${data.srt_url ? `<a href="${data.srt_url}" download>Download SRT</a>` : ""}
    `;
    setStatus("Clip exported successfully.");
  } catch (err) {
    setStatus(err.message, true);
  } finally {
    exportBtn.disabled = false;
  }
});
