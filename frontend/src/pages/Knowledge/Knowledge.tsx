import { useCallback, useEffect, useRef, useState } from "react";
import { useAuth } from "../../contexts/AuthContext";
import { Database, FileText, Plus, RefreshCw, Search, Trash2, Upload } from "lucide-react";
import Modal from "../../components/common/Modal";
import StatusBadge from "../../components/common/StatusBadge";
import {
  apiClient,
  type ApiKnowledgeDocument,
  type ApiKnowledgeSource,
} from "../../services/apiClient";
import { toastService } from "../../services/toastService";

const MAX_CLIENT_UPLOAD_BYTES = 10 * 1024 * 1024;

function formatFileSize(sizeBytes: number) {
  if (sizeBytes < 1024) return `${sizeBytes} B`;
  if (sizeBytes < 1024 * 1024) return `${(sizeBytes / 1024).toFixed(1)} KB`;
  return `${(sizeBytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatDate(isoString: string) {
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) return isoString;
  return date.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

type FilterTab = "all" | "rag-ready" | "processing" | "indexing" | "failed";

function Knowledge() {
  const { activeOrganization, isLoading: authLoading } = useAuth();
  const organizationId = activeOrganization?.id ?? null;
  const loadVersionRef = useRef(0);
  const [sources, setSources] = useState<ApiKnowledgeSource[]>([]);
  const [documents, setDocuments] = useState<ApiKnowledgeDocument[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [searchQuery, setSearchQuery] = useState("");
  const [filterTab, setFilterTab] = useState<FilterTab>("all");
  const [selectedDocumentId, setSelectedDocumentId] = useState<string | null>(null);

  // Upload / Ingest Modal state
  const [isIngestOpen, setIsIngestOpen] = useState(false);
  const [newDocName, setNewDocName] = useState("");
  const [newDocSource, setNewDocSource] = useState("");
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [isUploading, setIsUploading] = useState(false);

  // New Source Modal state
  const [isNewSourceOpen, setIsNewSourceOpen] = useState(false);
  const [newSourceName, setNewSourceName] = useState("");
  const [newSourceDesc, setNewSourceDesc] = useState("");
  const [isCreatingSource, setIsCreatingSource] = useState(false);

  // Action busy state
  const [isMutatingDoc, setIsMutatingDoc] = useState(false);

  const loadKnowledgeData = useCallback(async () => {
    if (authLoading) return;
    const version = ++loadVersionRef.current;

    if (!organizationId) {
      setSources([]);
      setDocuments([]);
      setSelectedDocumentId(null);
      setNewDocSource("");
      setIsLoading(false);
      return;
    }

    setIsLoading(true);
    setSources([]);
    setDocuments([]);
    setSelectedDocumentId(null);
    setNewDocSource("");

    try {
      const fetchedSources = await apiClient.knowledge.sources.list({
        organization_id: organizationId,
      });
      if (version !== loadVersionRef.current) return;
      setSources(fetchedSources);
      setNewDocSource(fetchedSources[0]?.id || "");

      const docArrays = await Promise.all(
        fetchedSources.map((src) =>
          apiClient.knowledge.documents.list(src.id, { organization_id: organizationId })
        )
      );
      if (version !== loadVersionRef.current) return;
      const mergedDocs = docArrays.flat();
      setDocuments(mergedDocs);
      setSelectedDocumentId((prev) =>
        prev && mergedDocs.some((d) => d.id === prev) ? prev : mergedDocs[0]?.id ?? null
      );
    } catch (err) {
      if (version !== loadVersionRef.current) return;
      const msg = err instanceof Error ? err.message : "Failed to load knowledge data.";
      toastService.show("Knowledge Load Failed", msg, "error");
    } finally {
      if (version === loadVersionRef.current) {
        setIsLoading(false);
      }
    }
  }, [authLoading, organizationId]);

  useEffect(() => {
    void loadKnowledgeData();
  }, [loadKnowledgeData]);

  const normalizedQuery = searchQuery.trim().toLowerCase();

  const filteredDocuments = documents.filter((doc) => {
    const source = sources.find((s) => s.id === doc.source_id);
    const matchesSearch = `${doc.name} ${doc.file_type} ${source?.name ?? ""}`
      .toLowerCase()
      .includes(normalizedQuery);

    if (!matchesSearch) return false;

    if (filterTab === "rag-ready") return doc.readiness === "Indexed";
    if (filterTab === "processing") return doc.status === "Processing";
    if (filterTab === "indexing") return doc.readiness === "Indexing";
    if (filterTab === "failed") return doc.status === "Failed" || doc.readiness === "IndexFailed";

    return true;
  });

  const selectedDocument = documents.find((doc) => doc.id === selectedDocumentId);
  const processingDocuments = documents.filter((doc) => doc.status === "Processing");
  const indexedDocuments = documents.filter((doc) => doc.readiness === "Indexed");
  const indexingDocuments = documents.filter((doc) => doc.readiness === "Indexing");

  const getSourceName = (doc: ApiKnowledgeDocument) =>
    sources.find((source) => source.id === doc.source_id)?.name ?? "Unknown source";

  const handleIngestDocument = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!organizationId || !newDocSource || !selectedFile) return;

    if (selectedFile.size > MAX_CLIENT_UPLOAD_BYTES) {
      toastService.show(
        "File Too Large",
        `Selected file exceeds the 10 MB upload limit (${formatFileSize(selectedFile.size)}).`,
        "error"
      );
      return;
    }

    setIsUploading(true);
    try {
      const uploaded = await apiClient.knowledge.documents.upload(
        newDocSource,
        organizationId,
        selectedFile,
        newDocName.trim() || undefined
      );

      setDocuments((prev) => [uploaded, ...prev]);
      setSelectedDocumentId(uploaded.id);
      setNewDocName("");
      setSelectedFile(null);
      setIsIngestOpen(false);

      if (uploaded.readiness === "Indexed") {
        toastService.show(
          "Document Indexed",
          `"${uploaded.name}" was extracted, chunked (${uploaded.chunk_count ?? 0} chunks), and indexed.`,
          "success"
        );
      } else {
        toastService.show(
          "Ingestion Incomplete",
          uploaded.error_message || `"${uploaded.name}" finished with status ${uploaded.status} / ${uploaded.readiness}.`,
          "error"
        );
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Failed to upload document.";
      toastService.show("Upload Failed", msg, "error");
    } finally {
      setIsUploading(false);
    }
  };

  const handleCreateSource = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!organizationId || !newSourceName.trim()) return;

    setIsCreatingSource(true);
    try {
      const created = await apiClient.knowledge.sources.create({
        organization_id: organizationId,
        name: newSourceName.trim(),
        description: newSourceDesc.trim() || undefined,
      });
      setSources((prev) => [...prev, created]);
      setNewDocSource((prev) => prev || created.id);
      setNewSourceName("");
      setNewSourceDesc("");
      setIsNewSourceOpen(false);
      toastService.show("Source Created", `Knowledge source "${created.name}" created.`, "success");
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Failed to create knowledge source.";
      toastService.show("Source Creation Failed", msg, "error");
    } finally {
      setIsCreatingSource(false);
    }
  };

  const handleReindexDocument = async () => {
    if (!organizationId || !selectedDocument) return;
    setIsMutatingDoc(true);
    try {
      const updated = await apiClient.knowledge.documents.reindex(
        selectedDocument.id,
        organizationId
      );
      setDocuments((prev) => prev.map((d) => (d.id === updated.id ? updated : d)));
      if (updated.readiness === "Indexed") {
        toastService.show(
          "Re-indexing Complete",
          `"${updated.name}" re-indexed (${updated.chunk_count ?? 0} chunks).`,
          "success"
        );
      } else {
        toastService.show(
          "Re-indexing Failed",
          updated.error_message || `Status: ${updated.status} / ${updated.readiness}`,
          "error"
        );
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Re-indexing failed.";
      toastService.show("Re-index Error", msg, "error");
    } finally {
      setIsMutatingDoc(false);
    }
  };

  const handleDeleteDocument = async () => {
    if (!organizationId || !selectedDocument) return;
    setIsMutatingDoc(true);
    try {
      await apiClient.knowledge.documents.delete(selectedDocument.id, {
        organization_id: organizationId,
      });
      const remaining = documents.filter((d) => d.id !== selectedDocument.id);
      setDocuments(remaining);
      setSelectedDocumentId(remaining[0]?.id ?? null);
      toastService.show("Document Deleted", `"${selectedDocument.name}" and its embeddings were deleted.`, "info");
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Failed to delete document.";
      toastService.show("Delete Error", msg, "error");
    } finally {
      setIsMutatingDoc(false);
    }
  };

  return (
    <div className="knowledge-page">
      <div className="page-header">
        <div>
          <h1>Knowledge Management</h1>
          <p>Organize, process, and index enterprise information available to ORVEX.</p>
        </div>

        <div style={{ display: "flex", gap: "10px" }}>
          <button
            className="secondary-button"
            type="button"
            disabled={!organizationId}
            onClick={() => setIsNewSourceOpen(true)}
          >
            <Plus size={16} /> New Source
          </button>
          <button
            className="primary-button"
            type="button"
            disabled={!organizationId || sources.length === 0}
            onClick={() => {
              setNewDocSource((prev) => prev || sources[0]?.id || "");
              setIsIngestOpen(true);
            }}
          >
            <Upload size={16} /> Ingest Document
          </button>
        </div>
      </div>

      {/* KPI Stats */}
      <div className="stats-grid knowledge-stats">
        <div className="stat-card">
          <span>Knowledge Documents</span>
          <strong>{documents.length}</strong>
          <small>Across your workspace</small>
        </div>
        <div className="stat-card">
          <span>Knowledge Sources</span>
          <strong>{sources.length}</strong>
          <small>Connected collections</small>
        </div>
        <div className="stat-card">
          <span>RAG Ready</span>
          <strong>{indexedDocuments.length}</strong>
          <small>Indexed for retrieval</small>
        </div>
        <div className="stat-card knowledge-processing-stat">
          <span>Pipeline Active</span>
          <strong>{processingDocuments.length + indexingDocuments.length}</strong>
          <small>Processing or indexing</small>
        </div>
      </div>

      {/* Sources Grid */}
      <section className="knowledge-section" aria-labelledby="knowledge-sources-title">
        <div className="knowledge-section-header">
          <div className="orvex-rail-header">
            <div>
              <h2 id="knowledge-sources-title">Knowledge Sources</h2>
              <p>Collections organizing information for your workspace.</p>
            </div>
          </div>
        </div>

        <div className="knowledge-source-grid">
          {sources.map((source) => {
            const sourceDocCount = documents.filter((doc) => doc.source_id === source.id).length;
            return (
              <article className="knowledge-source-card" key={source.id}>
                <div className="knowledge-source-icon" style={{ background: "#E4F1EF", color: "#0E6B63" }}>
                  <Database size={20} />
                </div>
                <div>
                  <h3>{source.name}</h3>
                  <p>{source.description || "No description provided."}</p>
                </div>
                <span>{sourceDocCount} documents</span>
              </article>
            );
          })}
          {!isLoading && sources.length === 0 && (
            <p className="knowledge-empty-state">No knowledge sources yet. Create a source to upload documents.</p>
          )}
        </div>
      </section>

      {/* Document Management Section */}
      <div className="knowledge-content-grid">
        <section className="dashboard-card knowledge-documents-card" aria-labelledby="knowledge-documents-title">
          <div className="knowledge-documents-header">
            <div className="orvex-rail-header">
              <div>
                <h2 id="knowledge-documents-title">Document Directory</h2>
                <p>Filter and inspect document readiness status.</p>
              </div>
            </div>

            <label className="knowledge-search" htmlFor="knowledge-search-input">
              <Search size={17} />
              <input
                id="knowledge-search-input"
                type="search"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="Search documents"
              />
            </label>
          </div>

          {/* Filter Bar */}
          <div style={{ display: "flex", gap: "8px", padding: "0 20px 16px 20px", borderBottom: "1px solid var(--orvex-border)" }}>
            {(["all", "rag-ready", "processing", "indexing", "failed"] as FilterTab[]).map((tab) => (
              <button
                key={tab}
                type="button"
                className={`secondary-button ${filterTab === tab ? "active" : ""}`}
                onClick={() => setFilterTab(tab)}
                style={{
                  fontSize: "12px",
                  padding: "4px 10px",
                  height: "30px",
                  textTransform: "capitalize",
                  background: filterTab === tab ? "#E4F1EF" : "transparent",
                  borderColor: filterTab === tab ? "#0E6B63" : "transparent",
                  color: filterTab === tab ? "#0E6B63" : "var(--orvex-text-secondary)",
                }}
              >
                {tab.replace("-", " ")}
              </button>
            ))}
          </div>

          <div className="knowledge-table-scroll">
            <table className="knowledge-table">
              <thead>
                <tr>
                  <th scope="col">Name</th>
                  <th scope="col">Type</th>
                  <th scope="col">Source</th>
                  <th scope="col">Size</th>
                  <th scope="col">Status</th>
                  <th scope="col">RAG Readiness</th>
                  <th scope="col">Updated</th>
                </tr>
              </thead>
              <tbody>
                {filteredDocuments.map((doc) => (
                  <tr
                    className={doc.id === selectedDocumentId ? "selected" : ""}
                    key={doc.id}
                    onClick={() => setSelectedDocumentId(doc.id)}
                    role="button"
                    tabIndex={0}
                    aria-selected={doc.id === selectedDocumentId}
                  >
                    <td>
                      <span className="knowledge-document-name">
                        <FileText size={16} style={{ color: "#0E6B63" }} />
                        {doc.name}
                      </span>
                    </td>
                    <td>{doc.file_type}</td>
                    <td>{getSourceName(doc)}</td>
                    <td>{formatFileSize(doc.size_bytes)}</td>
                    <td>
                      <StatusBadge status={doc.status} type="knowledge" />
                    </td>
                    <td>
                      <StatusBadge status={doc.readiness} type="knowledge" />
                    </td>
                    <td>{formatDate(doc.updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {!isLoading && filteredDocuments.length === 0 && (
            <p className="knowledge-empty-state">No documents match your filter.</p>
          )}
        </section>

        {/* Side Detail Panel */}
        <aside className="dashboard-card knowledge-detail-panel" aria-live="polite">
          {selectedDocument ? (
            <>
              <div className="knowledge-detail-icon" style={{ background: "#E4F1EF", color: "#0E6B63" }}>
                <FileText size={22} />
              </div>
              <p className="knowledge-detail-eyebrow">Document Details</p>
              <h2>{selectedDocument.name}</h2>
              <p className="knowledge-detail-summary">
                {selectedDocument.summary || "No summary available."}
              </p>

              <dl className="knowledge-detail-list">
                <div>
                  <dt>Type</dt>
                  <dd>{selectedDocument.file_type}</dd>
                </div>
                <div>
                  <dt>Source</dt>
                  <dd>{getSourceName(selectedDocument)}</dd>
                </div>
                <div>
                  <dt>Size</dt>
                  <dd>{formatFileSize(selectedDocument.size_bytes)}</dd>
                </div>
                <div>
                  <dt>Chunks</dt>
                  <dd>{selectedDocument.chunk_count ?? 0}</dd>
                </div>
                <div>
                  <dt>Status</dt>
                  <dd>
                    <StatusBadge status={selectedDocument.status} type="knowledge" />
                  </dd>
                </div>
                <div>
                  <dt>RAG State</dt>
                  <dd>
                    <StatusBadge status={selectedDocument.readiness} type="knowledge" />
                  </dd>
                </div>
                <div>
                  <dt>Updated</dt>
                  <dd>{formatDate(selectedDocument.updated_at)}</dd>
                </div>
              </dl>

              {selectedDocument.error_message && (
                <p style={{ color: "#B42318", fontSize: "13px", marginTop: "10px" }}>
                  {selectedDocument.error_message}
                </p>
              )}

              {selectedDocument.readiness === "Indexed" && (
                <p style={{ color: "#16745B", fontSize: "13px", fontWeight: 600, marginTop: "12px" }}>
                  ✓ RAG-Indexed & Ready for Assistant queries
                </p>
              )}

              <div className="knowledge-demo-controls" style={{ display: "flex", gap: "8px", marginTop: "16px" }}>
                <button
                  className="secondary-button"
                  type="button"
                  disabled={isMutatingDoc}
                  onClick={handleReindexDocument}
                >
                  <RefreshCw size={14} /> Re-index
                </button>
                <button
                  className="secondary-button knowledge-failure-button"
                  type="button"
                  disabled={isMutatingDoc}
                  onClick={handleDeleteDocument}
                >
                  <Trash2 size={14} /> Delete
                </button>
              </div>
            </>
          ) : (
            <div className="knowledge-detail-empty">
              <FileText size={22} />
              <p>Select a document to view details.</p>
            </div>
          )}
        </aside>
      </div>

      {/* Ingest Document Modal */}
      <Modal
        isOpen={isIngestOpen}
        onClose={() => !isUploading && setIsIngestOpen(false)}
        title="Ingest Enterprise Document"
        subtitle="Upload a file (.txt, .md, .pdf, .docx) to extract, chunk, and index."
      >
        <form className="settings-form" onSubmit={handleIngestDocument}>
          <div className="form-group">
            <label htmlFor="ingest-file">Document File</label>
            <input
              id="ingest-file"
              type="file"
              required
              accept=".txt,.md,.pdf,.docx"
              onChange={(e) => setSelectedFile(e.target.files?.[0] ?? null)}
            />
          </div>

          <div className="form-group">
            <label htmlFor="ingest-name">Document Title (optional)</label>
            <input
              id="ingest-name"
              type="text"
              placeholder="Defaults to uploaded filename"
              value={newDocName}
              onChange={(e) => setNewDocName(e.target.value)}
            />
          </div>

          <div className="form-group">
            <label htmlFor="ingest-source">Target Knowledge Source</label>
            <select
              id="ingest-source"
              value={newDocSource}
              onChange={(e) => setNewDocSource(e.target.value)}
            >
              {sources.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                </option>
              ))}
            </select>
          </div>

          <div style={{ display: "flex", justifyContent: "flex-end", gap: "10px", marginTop: "20px" }}>
            <button
              className="secondary-button"
              type="button"
              disabled={isUploading}
              onClick={() => setIsIngestOpen(false)}
            >
              Cancel
            </button>
            <button
              className="primary-button"
              type="submit"
              disabled={isUploading || !selectedFile || !newDocSource}
            >
              {isUploading ? "Uploading & Indexing..." : "Upload & Index"}
            </button>
          </div>
        </form>
      </Modal>

      {/* New Source Modal */}
      <Modal
        isOpen={isNewSourceOpen}
        onClose={() => !isCreatingSource && setIsNewSourceOpen(false)}
        title="Create Knowledge Source"
        subtitle="Add a new document collection for your organization."
      >
        <form className="settings-form" onSubmit={handleCreateSource}>
          <div className="form-group">
            <label htmlFor="source-name">Source Name</label>
            <input
              id="source-name"
              type="text"
              required
              placeholder="e.g. Security Policies"
              value={newSourceName}
              onChange={(e) => setNewSourceName(e.target.value)}
            />
          </div>

          <div className="form-group">
            <label htmlFor="source-desc">Description (optional)</label>
            <input
              id="source-desc"
              type="text"
              placeholder="What documents belong in this collection?"
              value={newSourceDesc}
              onChange={(e) => setNewSourceDesc(e.target.value)}
            />
          </div>

          <div style={{ display: "flex", justifyContent: "flex-end", gap: "10px", marginTop: "20px" }}>
            <button
              className="secondary-button"
              type="button"
              disabled={isCreatingSource}
              onClick={() => setIsNewSourceOpen(false)}
            >
              Cancel
            </button>
            <button className="primary-button" type="submit" disabled={isCreatingSource}>
              {isCreatingSource ? "Creating..." : "Create Source"}
            </button>
          </div>
        </form>
      </Modal>
    </div>
  );
}

export default Knowledge;
