import { useState } from "react";
import { Link } from "react-router-dom";
import { ArrowRight, Menu, X } from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
import { useAuth } from "../../contexts/AuthContext";
import ThemeToggle from "../common/ThemeToggle";

const NAV_LINKS = [
  { label: "Capabilities", href: "#capabilities" },
  { label: "Solutions", href: "#solutions" },
  { label: "Resources", href: "#resources" },
  { label: "Security", href: "#security" },
  { label: "About", href: "#about" },
];

function PublicNavbar() {
  const { isAuthenticated } = useAuth();
  const [mobileOpen, setMobileOpen] = useState(false);

  return (
    <header className="pub-nav">
      <div className="pub-container pub-nav-inner">
        <Link to="/" className="pub-brand" aria-label="ORVEX Home">
          <span className="orvex-logo-mark" aria-hidden="true">O</span>
          <span className="pub-brand-text">
            <strong>ORVEX</strong>
            <span>Enterprise AI</span>
          </span>
        </Link>

        <nav className="pub-nav-links" aria-label="Primary navigation">
          {NAV_LINKS.map((item) => (
            <a key={item.href} href={item.href} className="pub-nav-link">
              {item.label}
            </a>
          ))}
        </nav>

        <div className="pub-nav-actions">
          <ThemeToggle />
          {isAuthenticated ? (
            <Link to="/dashboard" className="pub-btn pub-btn-primary pub-btn-sm">
              <span>Open Workspace</span>
              <ArrowRight size={14} />
            </Link>
          ) : (
            <>
              <Link to="/login" className="pub-nav-login">
                Sign in
              </Link>
              <Link to="/register" className="pub-btn pub-btn-primary pub-btn-sm">
                <span>Get Started</span>
                <ArrowRight size={14} />
              </Link>
            </>
          )}

          <button
            type="button"
            className="pub-mobile-toggle"
            aria-label={mobileOpen ? "Close navigation menu" : "Open navigation menu"}
            aria-expanded={mobileOpen}
            onClick={() => setMobileOpen((prev) => !prev)}
          >
            {mobileOpen ? <X size={20} /> : <Menu size={20} />}
          </button>
        </div>
      </div>

      <AnimatePresence>
        {mobileOpen && (
          <motion.div
            className="pub-mobile-menu"
            initial={{ opacity: 0, height: 0 }}
            animate={{ opacity: 1, height: "auto" }}
            exit={{ opacity: 0, height: 0 }}
            transition={{ duration: 0.2 }}
          >
            <div className="pub-container pub-mobile-menu-inner">
              {NAV_LINKS.map((item) => (
                <a
                  key={item.href}
                  href={item.href}
                  className="pub-mobile-link"
                  onClick={() => setMobileOpen(false)}
                >
                  {item.label}
                </a>
              ))}
              <div className="pub-mobile-divider" />
              <div className="pub-mobile-theme-row">
                <span>Appearance</span>
                <ThemeToggle />
              </div>
              {isAuthenticated ? (
                <Link
                  to="/dashboard"
                  className="pub-btn pub-btn-primary"
                  onClick={() => setMobileOpen(false)}
                >
                  <span>Open Workspace</span>
                  <ArrowRight size={15} />
                </Link>
              ) : (
                <div className="pub-mobile-auth-btns">
                  <Link
                    to="/login"
                    className="pub-btn pub-btn-secondary"
                    onClick={() => setMobileOpen(false)}
                  >
                    Sign in
                  </Link>
                  <Link
                    to="/register"
                    className="pub-btn pub-btn-primary"
                    onClick={() => setMobileOpen(false)}
                  >
                    <span>Get Started</span>
                    <ArrowRight size={15} />
                  </Link>
                </div>
              )}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </header>
  );
}

export default PublicNavbar;
