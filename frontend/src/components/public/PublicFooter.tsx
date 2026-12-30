import { Link } from "react-router-dom";

function PublicFooter() {
  const year = new Date().getFullYear();

  return (
    <footer className="pub-footer">
      <div className="pub-container pub-footer-inner">
        <div className="pub-footer-brand">
          <Link to="/" className="pub-brand">
            <span className="orvex-logo-mark" aria-hidden="true">O</span>
            <span className="pub-brand-text">
              <strong>ORVEX</strong>
              <span>Enterprise Intelligence &amp; Agent Automation</span>
            </span>
          </Link>
          <p className="pub-footer-desc">
            Unify internal knowledge retrieval, AI assistants, coordinated agents,
            and workflow orchestration inside one tenant-isolated operations platform.
          </p>
        </div>

        <div className="pub-footer-cols">
          <div className="pub-footer-col">
            <h3>Platform</h3>
            <a href="#capabilities">Capabilities</a>
            <a href="#solutions">Solutions</a>
            <a href="#resources">Resources</a>
            <a href="#security">Security</a>
            <a href="#about">About</a>
          </div>
          <div className="pub-footer-col">
            <h3>Access</h3>
            <Link to="/login">Sign in</Link>
            <Link to="/register">Create Account</Link>
            <Link to="/dashboard">Workspace</Link>
          </div>
        </div>
      </div>

      <div className="pub-container pub-footer-bottom">
        <span>&copy; {year} ORVEX. Enterprise AI Operations Platform.</span>
        <span>Built with tenant-isolated RAG, RBAC, and workflow orchestration.</span>
      </div>
    </footer>
  );
}

export default PublicFooter;
