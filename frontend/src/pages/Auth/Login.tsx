import { useState, type FormEvent } from "react";
import { Link, Navigate, useLocation, useNavigate } from "react-router-dom";
import { AlertCircle, CheckCircle2, Eye, EyeOff } from "lucide-react";
import { motion } from "motion/react";
import { useAuth } from "../../contexts/AuthContext";
import { ApiError } from "../../services/apiClient";
import ThemeToggle from "../../components/common/ThemeToggle";

type LocationState = {
  from?: {
    pathname?: string;
    search?: string;
  };
};

function Login() {
  const { login, isAuthenticated, isLoading } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const state = (location.state as LocationState | null) ?? null;
  const redirectTarget =
    state?.from?.pathname &&
    state.from.pathname !== "/login" &&
    state.from.pathname !== "/"
      ? `${state.from.pathname}${state.from.search ?? ""}`
      : "/dashboard";

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  if (!isLoading && isAuthenticated) {
    return <Navigate to={redirectTarget} replace />;
  }

  const handleSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    setError(null);

    const trimmedEmail = email.trim();
    if (!trimmedEmail || !trimmedEmail.includes("@")) {
      setError("Please enter a valid email address.");
      return;
    }
    if (!password) {
      setError("Please enter your password.");
      return;
    }

    setSubmitting(true);
    try {
      await login(trimmedEmail, password);
      navigate(redirectTarget, { replace: true });
    } catch (err) {
      if (err instanceof ApiError) {
        setError(err.message);
      } else {
        setError("Unable to sign in right now. Please try again.");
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
            Enterprise AI operations,{" "}
            <span className="pub-gradient-text">grounded and governed.</span>
          </h2>
          <p>
            Sign in to access your organization&apos;s knowledge base, cited AI
            assistant, coordinated agents, and automated workflows.
          </p>
          <ul className="auth-aside-list">
            <li>
              <CheckCircle2 size={16} />
              <span>Argon2-hashed credentials &amp; signed JWT sessions</span>
            </li>
            <li>
              <CheckCircle2 size={16} />
              <span>Organization-scoped role-based access control</span>
            </li>
            <li>
              <CheckCircle2 size={16} />
              <span>Tenant-isolated PostgreSQL + pgvector retrieval</span>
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
              <h1>Sign in</h1>
              <p>Access your workspace, knowledge base, and AI assistant.</p>
            </div>

            {error && (
              <div className="auth-error" role="alert">
                <AlertCircle size={16} style={{ flexShrink: 0, marginTop: 1 }} />
                <span>{error}</span>
              </div>
            )}

            <form className="auth-form" onSubmit={handleSubmit} noValidate>
              <div className="auth-field">
                <label htmlFor="login-email">Email address</label>
                <input
                  id="login-email"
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
                <label htmlFor="login-password">Password</label>
                <div className="auth-input-wrap">
                  <input
                    id="login-password"
                    className="auth-input has-toggle"
                    type={showPassword ? "text" : "password"}
                    autoComplete="current-password"
                    placeholder="Enter your password"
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
              </div>

              <button className="auth-submit" type="submit" disabled={submitting}>
                {submitting && (
                  <span className="auth-spinner auth-spinner-sm" aria-hidden="true" />
                )}
                <span>{submitting ? "Signing in..." : "Sign in"}</span>
              </button>
            </form>

            <div className="auth-footer">
              Don&apos;t have an account? <Link to="/register">Create one</Link>
            </div>
          </motion.div>
        </div>
      </main>
    </div>
  );
}

export default Login;
