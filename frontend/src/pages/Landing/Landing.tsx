import { useState } from "react";
import { Link } from "react-router-dom";
import {
  ArrowRight,
  BarChart3,
  Bot,
  CheckCircle2,
  Database,
  FileText,
  KeyRound,
  Lock,
  Network,
  Shield,
  Sparkles,
  Users,
  Workflow,
} from "lucide-react";
import { motion } from "motion/react";
import PublicNavbar from "../../components/public/PublicNavbar";
import PublicFooter from "../../components/public/PublicFooter";
import RoboticsHeroSculpture from "../../components/public/RoboticsHeroSculpture";
import { useAuth } from "../../contexts/AuthContext";

const CAPABILITIES = [
  {
    icon: Bot,
    title: "AI Assistant",
    description:
      "Conduct grounded enterprise conversations with conversation history, citations, and transparent retrieval context.",
    accent: "gold",
  },
  {
    icon: Database,
    title: "Knowledge Intelligence",
    description:
      "Ingest internal documents into PostgreSQL with pgvector embeddings for tenant-isolated semantic search and RAG.",
    accent: "copper",
  },
  {
    icon: Network,
    title: "AI Agents",
    description:
      "Configure domain-specific agents with attached knowledge sources, tool bindings, and approval-aware execution.",
    accent: "gold",
  },
  {
    icon: Workflow,
    title: "Workflow Automation",
    description:
      "Design validated multi-step DAG workflows with human approval gates, status tracking, and structured execution logs.",
    accent: "copper",
  },
  {
    icon: BarChart3,
    title: "Enterprise Analytics",
    description:
      "Maintain operational visibility across assistant interactions, knowledge readiness, agents, and workflow runs.",
    accent: "gold",
  },
  {
    icon: Shield,
    title: "Tenant Security",
    description:
      "Enforce organization-scoped access controls, role-based permissions, and server-derived actor identity on every request.",
    accent: "copper",
  },
];

const HOW_IT_WORKS = [
  {
    step: "01",
    title: "Connect enterprise knowledge",
    description: "Upload internal TXT, Markdown, PDF, or DOCX files into tenant-isolated sources.",
  },
  {
    step: "02",
    title: "Activate AI intelligence",
    description: "Chunk content, generate vector embeddings, and enable cited RAG responses.",
  },
  {
    step: "03",
    title: "Coordinate agents",
    description: "Bind agents to approved knowledge sources and domain-specific instructions.",
  },
  {
    step: "04",
    title: "Automate workflows",
    description: "Connect triggers, agent steps, and human approval checkpoints in one DAG.",
  },
  {
    step: "05",
    title: "Monitor outcomes",
    description: "Track execution state, citation sources, and operational activity centrally.",
  },
];

const SECURITY_PILLARS = [
  {
    icon: KeyRound,
    title: "Modern Authentication",
    description:
      "Passwords are hashed with Argon2 and sessions use signed HS256 JWT access tokens with strict claim validation.",
  },
  {
    icon: Users,
    title: "Role-Based Access Control",
    description:
      "Every organization enforces least-privilege memberships across admin, member, and analyst roles.",
  },
  {
    icon: Lock,
    title: "Tenant Data Isolation",
    description:
      "Composite ownership constraints and mandatory organization checks prevent cross-tenant document, chat, or workflow access.",
  },
  {
    icon: Shield,
    title: "Server-Derived Identity",
    description:
      "API endpoints derive acting user identity from the verified token and membership rather than client-supplied IDs.",
  },
];

type PreviewTab = "assistant" | "knowledge" | "workflows";

function Landing() {
  const { isAuthenticated } = useAuth();
  const [previewTab, setPreviewTab] = useState<PreviewTab>("assistant");

  const primaryCtaTo = isAuthenticated ? "/dashboard" : "/register";
  const primaryCtaLabel = isAuthenticated ? "Open Workspace" : "Get Started";

  return (
    <div className="pub-page">
      <PublicNavbar />

      <main>
        {/* Hero Section */}
        <section className="pub-hero">
          <div className="pub-hero-bg" aria-hidden="true" />
          <div className="pub-container pub-hero-grid">
            <motion.div
              className="pub-hero-copy"
              initial={{ opacity: 0, y: 18 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.55, ease: "easeOut" }}
            >
              <div className="pub-eyebrow">
                <Sparkles size={13} />
                <span>Enterprise AI Operations Platform</span>
              </div>

              <h1 className="pub-hero-title">
                Intelligence That Moves Your{" "}
                <span className="pub-gradient-text">Enterprise Forward.</span>
              </h1>

              <p className="pub-hero-subtitle">
                Unify enterprise knowledge, AI agents and automated workflows in one
                intelligent operations platform.
              </p>

              <div className="pub-hero-ctas">
                <Link to={primaryCtaTo} className="pub-btn pub-btn-primary">
                  <span>{primaryCtaLabel}</span>
                  <ArrowRight size={16} />
                </Link>
                <a href="#solutions" className="pub-btn pub-btn-secondary">
                  Explore ORVEX
                </a>
              </div>

              <div className="pub-hero-pillars">
                <span>
                  <CheckCircle2 size={14} /> RAG with citations
                </span>
                <span>
                  <CheckCircle2 size={14} /> Tenant-isolated RBAC
                </span>
                <span>
                  <CheckCircle2 size={14} /> Human-in-the-loop workflows
                </span>
              </div>
            </motion.div>

            {/* Obsidian Robotics Humanoid Sculpture Centerpiece */}
            <RoboticsHeroSculpture />
          </div>
        </section>

        {/* Capabilities Showcase */}
        <section id="capabilities" className="pub-section">
          <div className="pub-container">
            <motion.div
              className="pub-section-head"
              initial={{ opacity: 0, y: 16 }}
              whileInView={{ opacity: 1, y: 0 }}
              viewport={{ once: true, amount: 0.3 }}
              transition={{ duration: 0.45 }}
            >
              <div className="pub-section-kicker">Platform Capabilities</div>
              <h2>Built for real enterprise AI operations</h2>
              <p>
                Every layer—from document ingestion to agent orchestration and tenant
                authorization—is designed to work together cleanly.
              </p>
            </motion.div>

            <div className="pub-cap-grid">
              {CAPABILITIES.map(({ icon: Icon, title, description, accent }, idx) => (
                <motion.article
                  key={title}
                  className={`pub-cap-card${idx < 2 ? " featured" : ""}`}
                  initial={{ opacity: 0, y: 18 }}
                  whileInView={{ opacity: 1, y: 0 }}
                  viewport={{ once: true, amount: 0.2 }}
                  transition={{ duration: 0.4, delay: idx * 0.05 }}
                >
                  <div className={`pub-cap-icon${accent === "copper" ? " copper" : ""}`}>
                    <Icon size={20} strokeWidth={2} />
                  </div>
                  <h3>{title}</h3>
                  <p>{description}</p>
                </motion.article>
              ))}
            </div>
          </div>
        </section>

        {/* Interactive Product Preview / Solutions */}
        <section id="solutions" className="pub-section pub-section-alt">
          <div className="pub-container">
            <motion.div
              className="pub-section-head"
              initial={{ opacity: 0, y: 16 }}
              whileInView={{ opacity: 1, y: 0 }}
              viewport={{ once: true, amount: 0.3 }}
              transition={{ duration: 0.45 }}
            >
              <div className="pub-section-kicker">Product Preview</div>
              <h2>One unified workspace for AI teams</h2>
              <p>
                Explore how conversations, indexed knowledge, and workflow steps connect
                inside ORVEX.
              </p>
            </motion.div>

            <div className="pub-preview-tabs" role="tablist" aria-label="Product preview views">
              <button
                type="button"
                role="tab"
                aria-selected={previewTab === "assistant"}
                className={`pub-preview-tab${previewTab === "assistant" ? " active" : ""}`}
                onClick={() => setPreviewTab("assistant")}
              >
                <Bot size={15} /> Assistant
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={previewTab === "knowledge"}
                className={`pub-preview-tab${previewTab === "knowledge" ? " active" : ""}`}
                onClick={() => setPreviewTab("knowledge")}
              >
                <Database size={15} /> Knowledge
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={previewTab === "workflows"}
                className={`pub-preview-tab${previewTab === "workflows" ? " active" : ""}`}
                onClick={() => setPreviewTab("workflows")}
              >
                <Workflow size={15} /> Workflows
              </button>
            </div>

            <div className="pub-preview-panel" role="tabpanel">
              <div className="pub-console-bar">
                <div className="pub-console-dots" aria-hidden="true">
                  <i />
                  <i />
                  <i />
                </div>
                <span className="pub-console-title">
                  {previewTab === "assistant" && "ORVEX / Assistant"}
                  {previewTab === "knowledge" && "ORVEX / Knowledge Base"}
                  {previewTab === "workflows" && "ORVEX / Workflow Orchestrator"}
                </span>
                <span className="pub-console-badge">Illustrative Demo Data</span>
              </div>

              {previewTab === "assistant" && (
                <div className="pub-preview-grid">
                  <div className="pub-preview-card">
                    <span>Retrieval</span>
                    <strong>Tenant-Scoped Search</strong>
                    <p>Queries only indexed document chunks belonging to the active organization.</p>
                  </div>
                  <div className="pub-preview-card">
                    <span>Grounding</span>
                    <strong>Context Injection</strong>
                    <p>Retrieved excerpts are passed as untrusted reference material to the LLM.</p>
                  </div>
                  <div className="pub-preview-card">
                    <span>Traceability</span>
                    <strong>Persisted Citations</strong>
                    <p>
                      <FileText size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                      Stores document name, source name, chunk ID, similarity score, and snippet.
                    </p>
                  </div>
                </div>
              )}

              {previewTab === "knowledge" && (
                <div className="pub-preview-grid">
                  <div className="pub-preview-card">
                    <span>Ingestion</span>
                    <strong>Multi-Format Extraction</strong>
                    <p>Supports TXT, Markdown, PDF, and DOCX uploads with file-size safeguards.</p>
                  </div>
                  <div className="pub-preview-card">
                    <span>Vectors</span>
                    <strong>PostgreSQL + pgvector</strong>
                    <p>Stores 384-dimensional embeddings with cosine similarity HNSW indexing.</p>
                  </div>
                  <div className="pub-preview-card">
                    <span>Lifecycle</span>
                    <strong>Safe Reindexing</strong>
                    <p>Tracks pending, processing, processed, and indexed states with retry support.</p>
                  </div>
                </div>
              )}

              {previewTab === "workflows" && (
                <div className="pub-preview-grid">
                  <div className="pub-preview-card">
                    <span>Graph</span>
                    <strong>Validated DAG Steps</strong>
                    <p>Detects cycles, orphan steps, and invalid edges before execution begins.</p>
                  </div>
                  <div className="pub-preview-card">
                    <span>Governance</span>
                    <strong>Human Approval Gates</strong>
                    <p>Pause runs in waiting_approval state until an authorized org member approves.</p>
                  </div>
                  <div className="pub-preview-card">
                    <span>Auditability</span>
                    <strong>Step Execution Logs</strong>
                    <p>Records server-verified actors, transitions, and status history per organization.</p>
                  </div>
                </div>
              )}
            </div>
            <p className="pub-demo-note">
              Note: All preview panels illustrate platform architecture and workflows using sample data.
            </p>
          </div>
        </section>

        {/* How ORVEX Works / Resources */}
        <section id="resources" className="pub-section">
          <div className="pub-container">
            <div className="pub-section-head">
              <div className="pub-section-kicker">How ORVEX Works</div>
              <h2>From raw knowledge to governed automation</h2>
              <p>
                A structured five-stage pipeline designed for clarity, control, and reliability.
              </p>
            </div>

            <div className="pub-steps">
              {HOW_IT_WORKS.map((item, idx) => (
                <motion.div
                  key={item.step}
                  className="pub-step"
                  initial={{ opacity: 0, y: 16 }}
                  whileInView={{ opacity: 1, y: 0 }}
                  viewport={{ once: true, amount: 0.25 }}
                  transition={{ duration: 0.35, delay: idx * 0.06 }}
                >
                  <span className="pub-step-num">STEP {item.step}</span>
                  <h3>{item.title}</h3>
                  <p>{item.description}</p>
                </motion.div>
              ))}
            </div>
          </div>
        </section>

        {/* Enterprise Trust & Security */}
        <section id="security" className="pub-section pub-section-alt">
          <div className="pub-container">
            <div className="pub-section-head">
              <div className="pub-section-kicker">Enterprise Trust &amp; Security</div>
              <h2>Security enforced at the API and database layers</h2>
              <p>
                Core protections implemented directly in the ORVEX backend and PostgreSQL schema.
              </p>
            </div>

            <div className="pub-security-grid">
              {SECURITY_PILLARS.map(({ icon: Icon, title, description }) => (
                <div key={title} className="pub-security-card">
                  <div className="pub-cap-icon copper" style={{ marginBottom: 0 }}>
                    <Icon size={20} />
                  </div>
                  <div>
                    <h3>{title}</h3>
                    <p>{description}</p>
                  </div>
                </div>
              ))}
            </div>
          </div>
        </section>

        {/* About & Final Enterprise Conversion CTA */}
        <section id="about" className="pub-section">
          <div className="pub-container">
            <div className="pub-cta-card">
              <div className="pub-cta-inner">
                <h2>Ready to explore ORVEX?</h2>
                <p>
                  Create an account to launch your isolated workspace, connect internal
                  knowledge, and run grounded AI operations.
                </p>
                <div className="pub-cta-btns">
                  <Link to={primaryCtaTo} className="pub-btn pub-btn-primary">
                    <span>{primaryCtaLabel}</span>
                    <ArrowRight size={16} />
                  </Link>
                  <Link to="/login" className="pub-btn pub-btn-secondary">
                    Sign in
                  </Link>
                </div>
              </div>
            </div>
          </div>
        </section>
      </main>

      <PublicFooter />
    </div>
  );
}

export default Landing;
