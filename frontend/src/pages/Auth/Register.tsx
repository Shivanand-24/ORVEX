import { useState, type FormEvent } from "react";
import { Link, Navigate, useNavigate } from "react-router-dom";
import { AlertCircle, CheckCircle2, Eye, EyeOff } from "lucide-react";
import { motion } from "motion/react";
import { useAuth } from "../../contexts/AuthContext";
import { ApiError } from "../../services/apiClient";
import ThemeToggle from "../../components/common/ThemeToggle";

const PASSWORD_MIN_LENGTH = 8;
const PASSWORD_MAX_LENGTH = 128;

function Register() {
  const { register, isAuthenticated, isLoading } = useAuth();
  const navigate = useNavigate();

  const [fullName, setFullName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  if (!isLoading && isAuthenticated) {
    return <Navigate to="/dashboard" replace />;
  }

  const handleSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    setError(null);

    const trimmedName = fullName.trim();
    const trimmedEmail = email.trim();

    if (!trimmedName) {
      setError("Please enter your full name.");
      return;
    }
    if (!trimmedEmail || !trimmedEmail.includes("@")) {
      setError("Please enter a valid email address.");
      return;
    }
    if (password.length < PASSWORD_MIN_LENGTH || !password.trim()) {
      setError(`Password must be at least ${PASSWORD_MIN_LENGTH} characters long.`);
      return;
    }
    if (password.length > PASSWORD_MAX_LENGTH) {
      setError(`Password must not exceed ${PASSWORD_MAX_LENGTH} characters.`);
      return;
    }
    if (password !== confirmPassword) {
      setError("Passwords do not match.");
      return;
    }

    setSubmitting(true);
    try {
      await register(trimmedEmail, trimmedName, password);
      navigate("/dashboard", { replace: true });
    } catch (err) {
      if (err instanceof ApiError) {
        setError(err.message);
      } else {
        setError("Unable to create your account right now. Please try again.");
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="auth-shell">
      <aside className="auth-aside" aria-hidden="false">
        <div className="auth-aside-top">
          <Link to="/" className="pub-brand">
            <span className="orvex-logo-mark" aria-hidden="true">O</span>
            <span className="pub-brand-text">
              <strong>ORVEX</strong>
              <span>Enterprise Intelligence</span>
            </span>
          </Link>
        </div>

        <div className="auth-aside-content">
          <h2>
            Launch your{" "}
            <span className="pub-gradient-text">AI operations workspace.</span>
          </h2>
          <p>
            Create an account to build tenant-isolated knowledge sources, deploy
            grounded AI assistants, and orchestrate enterprise workflows.
          </p>
          <ul className="auth-aside-list">
            <li>
              <CheckCircle2 size={16} />
              <span>Multi-format document ingestion &amp; vector indexing</span>
            </li>
            <li>
              <CheckCircle2 size={16} />
              <span>Source-cited AI assistant responses</span>
            </li>
            <li>
              <CheckCircle2 size={16} />
              <span>Strict per-organization isolation from day one</span>
            </li>
          </ul>
        </div>

        <div className="auth-aside-footer">
          ORVEX Enterprise AI Operations Platform
        </div>
      </aside>

      <main className="auth-main">
        <div className="auth-topbar">
          <Link to="/" className="auth-back-link">
            &larr; Back to ORVEX
          </Link>
          <ThemeToggle />
        </div>

        <div className="auth-form-center">
          <motion.div
            className="auth-card"
            initial={{ opacity: 0, y: 14 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.35, ease: "easeOut" }}
          >
            <Link to="/" className="pub-brand auth-brand-mobile">
              <span className="orvex-logo-mark" aria-hidden="true">O</span>
              <span className="pub-brand-text">
                <strong>ORVEX</strong>
                <span>Enterprise AI</span>
              </span>
            </Link>

            <div className="auth-header">
              <h1>Create account</h1>
              <p>Register to start using your ORVEX workspace.</p>
            </div>

            {error && (
              <div className="auth-error" role="alert">
                <AlertCircle size={16} style={{ flexShrink: 0, marginTop: 1 }} />
                <span>{error}</span>
              </div>
            )}

            <form className="auth-form" onSubmit={handleSubmit} noValidate>
              <div className="auth-field">
                <label htmlFor="register-name">Full name</label>
                <input
                  id="register-name"
                  className="auth-input"
                  type="text"
                  autoComplete="name"
                  placeholder="Jane Doe"
                  value={fullName}
                  onChange={(e) => setFullName(e.target.value)}
                  disabled={submitting}
                  maxLength={255}
                  required
                />
              </div>

              <div className="auth-field">
                <label htmlFor="register-email">Email address</label>
                <input
                  id="register-email"
                  className="auth-input"
                  type="email"
                  autoComplete="email"
                  placeholder="you@company.com"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  disabled={submitting}
                  required
                />
              </div>

              <div className="auth-field">
                <label htmlFor="register-password">Password</label>
                <div className="auth-input-wrap">
                  <input
                    id="register-password"
                    className="auth-input has-toggle"
                    type={showPassword ? "text" : "password"}
                    autoComplete="new-password"
                    placeholder="Create a password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    disabled={submitting}
                    required
                  />
                  <button
                    type="button"
                    className="auth-password-toggle"
                    aria-label={showPassword ? "Hide password" : "Show password"}
                    onClick={() => setShowPassword((prev) => !prev)}
                    disabled={submitting}
                  >
                    {showPassword ? <EyeOff size={16} /> : <Eye size={16} />}
                  </button>
                </div>
                <span className="auth-hint">Minimum 8 characters.</span>
              </div>

              <div className="auth-field">
                <label htmlFor="register-confirm-password">Confirm password</label>
                <input
                  id="register-confirm-password"
                  className="auth-input"
                  type={showPassword ? "text" : "password"}
                  autoComplete="new-password"
                  placeholder="Re-enter your password"
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.target.value)}
                  disabled={submitting}
                  required
                />
              </div>

              <button className="auth-submit" type="submit" disabled={submitting}>
                {submitting && (
                  <span className="auth-spinner auth-spinner-sm" aria-hidden="true" />
                )}
                <span>{submitting ? "Creating account..." : "Create account"}</span>
              </button>
            </form>

            <div className="auth-footer">
              Already have an account? <Link to="/login">Sign in</Link>
            </div>
          </motion.div>
        </div>
      </main>
    </div>
  );
}

export default Register;
