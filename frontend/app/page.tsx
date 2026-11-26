
"use client";

import { useCallback, useEffect, useRef, useState } from "react";

const API =
  process.env.NEXT_PUBLIC_API_BASE_URL ||
  "http://127.0.0.1:8000/api/v1";

// ---------------------------------------------------------
// TYPES
// ---------------------------------------------------------

type Metadata = {
  title?: string;
  author?: string;
  publisher?: string;
  category?: string;
  review_required?: boolean;
  review_reasons?: string[];
  [key: string]: any;
};

type Job = {
  id: string;
  filename: string;
  size_bytes: number;
  status: string;
  stage: string;
  message: string;
  progress: number;
  metadata: Metadata;
  output_available: boolean;
  created_at: string | null;
};

type MetadataForm = {
  title: string;
  author: string;
  publisher: string;
  category: string;
};

const emptyMetadata: MetadataForm = {
  title: "",
  author: "",
  publisher: "",
  category: "",
};

// ---------------------------------------------------------
// HELPERS
// ---------------------------------------------------------

function metadataFormFromJob(job: Job): MetadataForm {
  return {
    title: job.metadata?.title || "",
    author: job.metadata?.author || "",
    publisher: job.metadata?.publisher || "",
    category: job.metadata?.category || "",
  };
}

function normalizeJobs(data: any): Job[] {
  const items = Array.isArray(data)
    ? data
    : Array.isArray(data?.jobs)
      ? data.jobs
      : [];

  return items.map((job: any) => ({
    ...job,
    progress: Math.max(
      0,
      Math.min(100, Number(job.progress ?? 0))
    ),
    metadata: job.metadata || {},
    output_available: Boolean(job.output_available),
  }));
}

async function readApiResponse(response: Response): Promise<any> {
  const responseText = await response.text();

  if (!responseText) return {};

  try {
    return JSON.parse(responseText);
  } catch {
    return { detail: responseText };
  }
}

function getApiError(data: any, fallback: string): string {
  const detail = data?.detail;

  if (typeof detail === "string") return detail;

  if (Array.isArray(detail)) {
    return detail
      .map((item: any) => {
        const location = Array.isArray(item.loc)
          ? item.loc.join(" → ")
          : "Request";

        return `${location}: ${item.msg || "Invalid value"}`;
      })
      .join("\n");
  }

  if (detail && typeof detail === "object") {
    return JSON.stringify(detail);
  }

  return fallback;
}

function errorMessage(error: unknown): string {
  return error instanceof Error
    ? error.message
    : "Something went wrong.";
}

function formatFileSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) {
    return "Unknown size";
  }

  return `${(bytes / 1048576).toFixed(2)} MB`;
}

function clampProgress(value: number): number {
  return Math.max(0, Math.min(100, Number(value) || 0));
}

// ---------------------------------------------------------
// PROGRESS BAR
// ---------------------------------------------------------

function ProgressBar({
  value,
  height = 9,
}: {
  value: number;
  height?: number;
}) {
  const progress = clampProgress(value);

  return (
    <div
      role="progressbar"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={progress}
      style={{
        width: "100%",
        height,
        background: "#e8edf2",
        borderRadius: 20,
        overflow: "hidden",
      }}
    >
      <div
        style={{
          width: `${progress}%`,
          height: "100%",
          background:
            progress >= 100 ? "#16a36a" : "#2878d0",
          borderRadius: 20,
          transition: "width 0.5s ease",
        }}
      />
    </div>
  );
}

// ---------------------------------------------------------
// MAIN COMPONENT
// ---------------------------------------------------------

export default function Home() {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [files, setFiles] = useState<FileList | null>(null);

  const [busy, setBusy] = useState(false);
  const [savingId, setSavingId] = useState("");
  const [editingId, setEditingId] = useState("");

  const [metadataForm, setMetadataForm] =
    useState<MetadataForm>(emptyMetadata);

  const [note, setNote] = useState("");
  const [noteType, setNoteType] = useState<
    "success" | "error" | "info"
  >("info");

  const pollingRef = useRef(false);

  // -------------------------------------------------------
  // MESSAGE HELPER
  // -------------------------------------------------------

  function showMessage(
    message: string,
    type: "success" | "error" | "info" = "info"
  ) {
    setNote(message);
    setNoteType(type);
  }

  // -------------------------------------------------------
  // FETCH JOBS
  // -------------------------------------------------------

  const refresh = useCallback(async (): Promise<Job[]> => {
    const response = await fetch(`${API}/jobs`, {
      method: "GET",
      cache: "no-store",
      headers: {
        Accept: "application/json",
      },
    });

    const data = await readApiResponse(response);

    if (!response.ok) {
      throw new Error(
        getApiError(data, `Could not load jobs (${response.status}).`)
      );
    }

    const latestJobs = normalizeJobs(data);
    setJobs(latestJobs);

    return latestJobs;
  }, []);

  // -------------------------------------------------------
  // INITIAL API CONNECTION
  // -------------------------------------------------------

  useEffect(() => {
    let active = true;

    async function initialize() {
      try {
        const response = await fetch(`${API}/health`, {
          cache: "no-store",
        });

        const data = await readApiResponse(response);

        if (!response.ok) {
          throw new Error(
            getApiError(data, "Backend health check failed.")
          );
        }

        const latestJobs = await refresh();

        if (active) {
          setJobs(latestJobs);
          showMessage(
            "Backend connected successfully. Migration queue loaded.",
            "success"
          );
        }
      } catch (error) {
        if (active) {
          showMessage(
            `API connection failed: ${errorMessage(error)}`,
            "error"
          );
        }
      }
    }

    initialize();

    return () => {
      active = false;
    };
  }, [refresh]);

  // -------------------------------------------------------
  // AUTOMATIC LIVE PROGRESS POLLING
  // -------------------------------------------------------

  const hasProcessingJobs = jobs.some(
    (job) => job.status === "processing"
  );

  useEffect(() => {
    if (!hasProcessingJobs) return;

    const interval = window.setInterval(async () => {
      // Prevent overlapping refresh requests.
      if (pollingRef.current) return;

      pollingRef.current = true;

      try {
        await refresh();
      } catch (error) {
        console.error("LIVE PROGRESS REFRESH ERROR:", error);
      } finally {
        pollingRef.current = false;
      }
    }, 1500);

    return () => {
      window.clearInterval(interval);
    };
  }, [hasProcessingJobs, refresh]);

  // -------------------------------------------------------
  // FILE SELECTION
  // -------------------------------------------------------

  function handleFileSelection(
    event: React.ChangeEvent<HTMLInputElement>
  ) {
    const selectedFiles = event.target.files;

    if (!selectedFiles?.length) {
      setFiles(null);
      return;
    }

    const invalidFiles = Array.from(selectedFiles).filter(
      (file) => !file.name.toLowerCase().endsWith(".pdf")
    );

    if (invalidFiles.length) {
      showMessage(
        `Only PDF files are accepted. Invalid: ${invalidFiles
          .map((file) => file.name)
          .join(", ")}`,
        "error"
      );

      event.target.value = "";
      setFiles(null);
      return;
    }

    setFiles(selectedFiles);

    showMessage(
      `${selectedFiles.length} PDF file(s) selected.`,
      "info"
    );
  }

  // -------------------------------------------------------
  // BULK PDF UPLOAD
  // -------------------------------------------------------

  async function upload() {
    if (!files?.length) {
      showMessage("Please select at least one PDF.", "error");
      return;
    }

    setBusy(true);

    showMessage(
      "Uploading PDFs and extracting metadata. Please wait...",
      "info"
    );

    try {
      const form = new FormData();

      Array.from(files).forEach((file) => {
        form.append("files", file, file.name);
      });

      const response = await fetch(`${API}/jobs/upload`, {
        method: "POST",
        body: form,
      });

      const data = await readApiResponse(response);

      console.log("UPLOAD HTTP STATUS:", response.status);
      console.log("UPLOAD BACKEND RESPONSE:", data);

      if (!response.ok) {
        throw new Error(
          getApiError(data, `PDF upload failed (${response.status}).`)
        );
      }

      const uploadedJobs = normalizeJobs(data);

      if (!uploadedJobs.length) {
        throw new Error(
          "Upload response did not contain any migration jobs."
        );
      }

      setFiles(null);

      const fileInput = document.getElementById(
        "pdf-upload"
      ) as HTMLInputElement | null;

      if (fileInput) fileInput.value = "";

      const latestJobs = await refresh();

      const uploadedJob = uploadedJobs[0];

      const selectedJob =
        latestJobs.find((job) => job.id === uploadedJob.id) ||
        uploadedJob;

      setEditingId(selectedJob.id);
      setMetadataForm(metadataFormFromJob(selectedJob));

      const detected = metadataFormFromJob(selectedJob);

      const detectedCount = Object.values(detected).filter(
        (value) => value.trim().length > 0
      ).length;

      showMessage(
        `Successfully uploaded ${uploadedJobs.length} PDF(s). ` +
          `${detectedCount} of 4 metadata fields detected for ` +
          `${selectedJob.filename}. Please review the metadata.`,
        "success"
      );
    } catch (error) {
      console.error("PDF UPLOAD ERROR:", error);
      showMessage(errorMessage(error), "error");
    } finally {
      setBusy(false);
    }
  }

  // -------------------------------------------------------
  // PROCESS PDF
  // -------------------------------------------------------

  async function process(id: string) {
    setBusy(true);

    showMessage(
      "PDF processing started. Live progress will update automatically.",
      "info"
    );

    try {
      // Immediately show processing state in the UI.
      setJobs((previous) =>
        previous.map((job) =>
          job.id === id
            ? {
                ...job,
                status: "processing",
                stage: "initializing",
                progress: 0,
                message: "Starting PDF processing...",
              }
            : job
        )
      );

      const response = await fetch(
        `${API}/jobs/${encodeURIComponent(id)}/process`,
        {
          method: "POST",
          headers: {
            Accept: "application/json",
          },
        }
      );

      const data = await readApiResponse(response);

      if (!response.ok) {
        throw new Error(
          getApiError(data, `Processing failed (${response.status}).`)
        );
      }

      showMessage(
        `${data.filename}: ${data.status} — ${data.message}`,
        data.status === "completed" ? "success" : "info"
      );

      await refresh();
    } catch (error) {
      console.error("PDF PROCESSING ERROR:", error);

      showMessage(errorMessage(error), "error");

      try {
        await refresh();
      } catch (refreshError) {
        console.error(refreshError);
      }
    } finally {
      setBusy(false);
    }
  }

  // -------------------------------------------------------
  // OPEN METADATA EDITOR
  // -------------------------------------------------------

  function startEditing(job: Job) {
    setEditingId(job.id);
    setMetadataForm(metadataFormFromJob(job));

    showMessage(
      `Reviewing metadata for ${job.filename}.`,
      "info"
    );
  }

  // -------------------------------------------------------
  // CANCEL METADATA EDITOR
  // -------------------------------------------------------

  function cancelEditing() {
    setEditingId("");
    setMetadataForm(emptyMetadata);
  }

  // -------------------------------------------------------
  // UPDATE METADATA FIELD
  // -------------------------------------------------------

  function updateField(
    field: keyof MetadataForm,
    value: string
  ) {
    setMetadataForm((previous) => ({
      ...previous,
      [field]: value,
    }));
  }

  // -------------------------------------------------------
  // SAVE METADATA
  // -------------------------------------------------------

  async function saveMetadata(id: string) {
    setSavingId(id);

    showMessage("Saving metadata...", "info");

    try {
      const response = await fetch(
        `${API}/jobs/${encodeURIComponent(id)}/metadata`,
        {
          method: "PUT",
          headers: {
            "Content-Type": "application/json",
            Accept: "application/json",
          },
          body: JSON.stringify(metadataForm),
        }
      );

      const data = await readApiResponse(response);

      if (!response.ok) {
        throw new Error(
          getApiError(data, `Metadata save failed (${response.status}).`)
        );
      }

      await refresh();

      setEditingId("");
      setMetadataForm(emptyMetadata);

      showMessage(
        `Metadata saved for ${data.filename || "this PDF"}.`,
        "success"
      );
    } catch (error) {
      console.error("METADATA SAVE ERROR:", error);
      showMessage(errorMessage(error), "error");
    } finally {
      setSavingId("");
    }
  }

  // -------------------------------------------------------
  // MANUAL REFRESH
  // -------------------------------------------------------

  async function handleRefresh() {
    try {
      await refresh();

      showMessage(
        "Migration queue refreshed successfully.",
        "success"
      );
    } catch (error) {
      showMessage(errorMessage(error), "error");
    }
  }

  // -------------------------------------------------------
  // STATISTICS
  // -------------------------------------------------------

  const needsReviewCount = jobs.filter(
    (job) =>
      job.status === "needs_review" ||
      job.metadata?.review_required === true
  ).length;

  const completedCount = jobs.filter(
    (job) => job.status === "completed"
  ).length;

  const failedCount = jobs.filter((job) =>
    ["failed", "timeout"].includes(job.status)
  ).length;

  const processingCount = jobs.filter(
    (job) => job.status === "processing"
  ).length;

  // Overall progress across all jobs currently in the queue.
  const overallProgress = jobs.length
    ? Math.round(
        jobs.reduce((total, job) => {
          const progress =
            job.status === "completed"
              ? 100
              : clampProgress(job.progress);

          return total + progress;
        }, 0) / jobs.length
      )
    : 0;

  const editingJob = jobs.find(
    (job) => job.id === editingId
  );

  // -------------------------------------------------------
  // UI
  // -------------------------------------------------------

  return (
    <main>
      {/* SIDEBAR */}

      <aside>
        <div className="brand">
          ◈ AsariyaForum
          <span>Digital Library</span>
        </div>

        <nav>
          <b>▣ Bulk Migration Utility</b>
          <span>Metadata Inspector</span>
          <span>PDF Sanitizer</span>
          <span>Processing Queue</span>
          <span>Logs & Reports</span>
          <span>Settings</span>
        </nav>

        <footer>
          KNOWLEDGE • FAITH • SERVICE
          <br />
          Local workspace
        </footer>
      </aside>

      {/* MAIN CONTENT */}

      <section className="main">

        {/* HEADER */}

        <header>
          <div>
            <small>ADMIN WORKSPACE / DIGITAL LIBRARY</small>

            <h1>Bulk Migration Utility</h1>

            <p>
              Upload, inspect, process and review PDF books locally.
            </p>
          </div>

          <div className="pill">
            ● Local storage
          </div>
        </header>

        {/* DASHBOARD STATISTICS */}

        <div className="stats">
          <article>
            <small>Total jobs</small>
            <strong>{jobs.length}</strong>
          </article>

          <article>
            <small>Needs review</small>
            <strong>{needsReviewCount}</strong>
          </article>

          <article>
            <small>Completed</small>
            <strong>{completedCount}</strong>
          </article>

          <article>
            <small>Failed / timeout</small>
            <strong>{failedCount}</strong>
          </article>
        </div>

        {/* OVERALL BATCH PROGRESS */}

        <div className="panel">
          <div className="panelhead">
            <div>
              <h2>Overall Batch Progress</h2>

              <p className="muted">
                Combined progress of all PDFs in the migration queue.
              </p>
            </div>

            <strong
              style={{
                fontSize: 25,
                color: "#2878d0",
              }}
            >
              {overallProgress}%
            </strong>
          </div>

          <ProgressBar value={overallProgress} height={13} />

          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 10,
              marginTop: 12,
            }}
          >
            <small className="muted">
              {processingCount} PDF(s) processing
            </small>

            <small className="muted">
              {completedCount} completed
            </small>

            <small className="muted">
              {failedCount} failed
            </small>
          </div>

          {processingCount > 0 && (
            <p className="muted" style={{ marginTop: 12 }}>
              ● Live updates active — refreshing every 1.5 seconds.
            </p>
          )}
        </div>

        {/* UPLOAD PANEL */}

        <div className="panel">
          <h2>Upload PDF books</h2>

          <p className="muted">
            Select multiple PDFs. Metadata extraction will run during upload.
          </p>

          <input
            id="pdf-upload"
            type="file"
            accept="application/pdf,.pdf"
            multiple
            disabled={busy}
            onChange={handleFileSelection}
          />

          {files?.length ? (
            <p className="muted">
              {files.length} PDF(s) selected
            </p>
          ) : null}

          <button
            disabled={busy || !files?.length}
            onClick={upload}
          >
            {busy
              ? "Please wait..."
              : `Upload ${files?.length || 0} file(s)`}
          </button>

          <button
            className="secondary"
            disabled={busy}
            onClick={handleRefresh}
          >
            Refresh queue
          </button>

          {note && (
            <p
              className={`notice ${noteType}`}
              role="status"
              aria-live="polite"
            >
              {note}
            </p>
          )}
        </div>

        {/* MIGRATION QUEUE */}

        <div className="panel">
          <div className="panelhead">
            <div>
              <h2>Migration Queue</h2>

              <p className="muted">
                Review metadata before processing and publication.
              </p>
            </div>

            <span>{jobs.length} jobs</span>
          </div>

          <div className="tablewrap">
            <table>
              <thead>
                <tr>
                  <th>File</th>
                  <th>Status</th>
                  <th>Stage</th>
                  <th>Progress</th>
                  <th>Metadata clues</th>
                  <th>Actions</th>
                </tr>
              </thead>

              <tbody>
                {jobs.map((job) => {
                  const progress =
                    job.status === "completed"
                      ? 100
                      : clampProgress(job.progress);

                  return (
                    <tr key={job.id}>
                      <td>
                        <b>{job.filename}</b>

                        <small>
                          {formatFileSize(job.size_bytes)}
                        </small>
                      </td>

                      <td>
                        <span className={`status ${job.status}`}>
                          {job.status.replaceAll("_", " ")}
                        </span>
                      </td>

                      <td>
                        <b>{job.stage || "Unknown"}</b>

                        {job.message && (
                          <small style={{ maxWidth: 180 }}>
                            {job.message}
                          </small>
                        )}
                      </td>

                      <td style={{ minWidth: 150 }}>
                        <div
                          style={{
                            display: "flex",
                            justifyContent: "space-between",
                            marginBottom: 7,
                            gap: 8,
                          }}
                        >
                          <b>{progress}%</b>

                          {job.status === "processing" && (
                            <small>Live</small>
                          )}
                        </div>

                        <ProgressBar value={progress} />

                        {job.status === "completed" && (
                          <small style={{ color: "#16a36a" }}>
                            Completed
                          </small>
                        )}

                        {job.status === "failed" && (
                          <small style={{ color: "#d33" }}>
                            Processing failed
                          </small>
                        )}
                      </td>

                      <td>
                        {job.metadata?.title || "Title unknown"}

                        <small>
                          Author: {job.metadata?.author || "Needs review"}
                        </small>

                        <small>
                          Publisher: {job.metadata?.publisher || "Not set"}
                        </small>

                        <small>
                          Category: {job.metadata?.category || "Not set"}
                        </small>
                      </td>

                      <td>
                        <button
                          className="small"
                          disabled={
                            busy ||
                            !!savingId ||
                            job.status === "processing"
                          }
                          onClick={() => startEditing(job)}
                        >
                          Edit Metadata
                        </button>

                        <br />

                        <button
                          className="small"
                          disabled={
                            busy ||
                            !!savingId ||
                            job.status === "processing"
                          }
                          onClick={() => process(job.id)}
                        >
                          {job.status === "processing"
                            ? "Processing..."
                            : "Process copy"}
                        </button>

                        {job.output_available && (
                          <>
                            <br />

                            <a
                              className="download"
                              href={`${API}/jobs/${encodeURIComponent(
                                job.id
                              )}/download`}
                            >
                              Download
                            </a>
                          </>
                        )}
                      </td>
                    </tr>
                  );
                })}

                {!jobs.length && (
                  <tr>
                    <td colSpan={6}>
                      <p className="empty">
                        No PDFs uploaded yet.
                      </p>
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* METADATA INSPECTOR */}

        {editingId && (
          <div className="panel">
            <div className="panelhead">
              <div>
                <h2>Review Book Metadata</h2>

                <p className="muted">
                  {editingJob?.filename || "Selected PDF"}
                </p>

                <p className="muted">
                  Automatically extracted values are filled below.
                  Correct missing or inaccurate information before saving.
                </p>
              </div>

              <button
                className="secondary"
                disabled={!!savingId}
                onClick={cancelEditing}
              >
                Cancel
              </button>
            </div>

            <div
              style={{
                display: "grid",
                gridTemplateColumns:
                  "repeat(auto-fit, minmax(220px, 1fr))",
                gap: 16,
              }}
            >
              <label>
                Title

                <input
                  type="text"
                  value={metadataForm.title}
                  onChange={(event) =>
                    updateField("title", event.target.value)
                  }
                  placeholder="Book title"
                />
              </label>

              <label>
                Author

                <input
                  type="text"
                  value={metadataForm.author}
                  onChange={(event) =>
                    updateField("author", event.target.value)
                  }
                  placeholder="Author name"
                />
              </label>

              <label>
                Publisher

                <input
                  type="text"
                  value={metadataForm.publisher}
                  onChange={(event) =>
                    updateField("publisher", event.target.value)
                  }
                  placeholder="Publisher name"
                />
              </label>

              <label>
                Category

                <input
                  type="text"
                  value={metadataForm.category}
                  onChange={(event) =>
                    updateField("category", event.target.value)
                  }
                  placeholder="Hadith, Fiqh, Tafsir..."
                />
              </label>
            </div>

            {editingJob?.metadata?.review_reasons?.length ? (
              <div className="muted">
                <b>Review notes:</b>

                <ul>
                  {editingJob.metadata.review_reasons.map(
                    (reason, index) => (
                      <li key={index}>{reason}</li>
                    )
                  )}
                </ul>
              </div>
            ) : null}

            <p className="muted">
              Saving metadata does not overwrite the original PDF.
            </p>

            <button
              disabled={!!savingId}
              onClick={() => saveMetadata(editingId)}
            >
              {savingId === editingId
                ? "Saving..."
                : "Save Metadata"}
            </button>
          </div>
        )}

        {/* FOOTNOTE */}

        <div className="footnote">
          Safety: Review every processed PDF before publication.
          OCR and branding detection may require manual verification.
        </div>
      </section>
    </main>
  );
}
