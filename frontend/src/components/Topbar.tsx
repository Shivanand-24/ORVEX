import { useEffect, useState } from "react";
import { Bell, Building2, ChevronDown, Search, ShieldCheck } from "lucide-react";
import GlobalSearchModal from "./common/GlobalSearchModal";
import NotificationPanel from "./common/NotificationPanel";
import ProfileMenu from "./common/ProfileMenu";
import ThemeToggle from "./common/ThemeToggle";
import { useAuth } from "../contexts/AuthContext";
import { notificationService } from "../services/notificationService";

function getUserInitials(fullName?: string | null): string {
  const cleaned = (fullName ?? "").trim();
  if (!cleaned) return "U";
  const parts = cleaned.split(/\s+/);
  if (parts.length === 1) return parts[0].slice(0, 1).toUpperCase();
  return `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase();
}

function Topbar() {
  const { user, organizations, activeOrganization, setActiveOrganization } = useAuth();
  const [isSearchOpen, setIsSearchOpen] = useState(false);
  const [isNotificationsOpen, setIsNotificationsOpen] = useState(false);
  const [isProfileOpen, setIsProfileOpen] = useState(false);
  const [unreadCount, setUnreadCount] = useState(() =>
    notificationService.getUnreadCount()
  );

  useEffect(() => {
    return notificationService.subscribe(() => {
      setUnreadCount(notificationService.getUnreadCount());
    });
  }, []);

  return (
    <header className="topbar">
      {/* Global Command Search Bar */}
      <div
        className="topbar-search"
        onClick={() => setIsSearchOpen(true)}
        role="button"
        tabIndex={0}
        aria-label="Open command palette search dialog"
      >
        <Search size={16} className="topbar-search-icon" />

        <input
          type="text"
          placeholder="Search ORVEX..."
          aria-label="Search ORVEX"
          readOnly
        />

        <span className="search-shortcut">⌘ K</span>
      </div>

      {/* Topbar Right Actions */}
      <div className="topbar-actions" style={{ position: "relative" }}>
        <ThemeToggle />

        {/* Workspace Selector */}
        {organizations.length > 0 && (
          <div
            className="security-status"
            title="Active workspace organization"
            style={{ gap: 6, padding: "4px 8px" }}
          >
            <Building2 size={14} strokeWidth={2} />
            <select
              aria-label="Select active workspace"
              value={activeOrganization?.id ?? ""}
              onChange={(e) => setActiveOrganization(e.target.value)}
              style={{
                border: "none",
                background: "transparent",
                color: "inherit",
                fontSize: 12.5,
                fontWeight: 500,
                cursor: "pointer",
                outline: "none",
                maxWidth: 160,
              }}
            >
              {organizations.map((org) => (
                <option key={org.id} value={org.id}>
                  {org.name}
                </option>
              ))}
            </select>
          </div>
        )}

        {/* Security Indicator Pill */}
        <div
          className="security-status"
          title="Workspace security status: Encrypted & compliant"
        >
          <ShieldCheck size={15} strokeWidth={2} />
          <span>Secure Workspace</span>
        </div>

        {/* Notifications Button */}
        <button
          className="icon-button"
          type="button"
          aria-label="Notifications"
          onClick={() => {
            setIsNotificationsOpen((prev) => !prev);
            setIsProfileOpen(false);
          }}
          title="Toggle Notifications"
          style={{ position: "relative" }}
        >
          <Bell size={18} strokeWidth={2} />
          {unreadCount > 0 && <span className="notification-dot-badge" />}
        </button>

        {/* Profile Button */}
        <button
          className="profile-button"
          type="button"
          aria-label="Open profile menu"
          onClick={() => {
            setIsProfileOpen((prev) => !prev);
            setIsNotificationsOpen(false);
          }}
        >
          <div className="profile-avatar">{getUserInitials(user?.full_name)}</div>

          <div className="profile-info">
            <strong>{user?.full_name || "User"}</strong>
            <span>{activeOrganization?.name || "No workspace"}</span>
          </div>

          <ChevronDown size={14} strokeWidth={2} className="profile-chevron" />
        </button>

        {/* Popovers */}
        <NotificationPanel
          isOpen={isNotificationsOpen}
          onClose={() => setIsNotificationsOpen(false)}
        />
        <ProfileMenu
          isOpen={isProfileOpen}
          onClose={() => setIsProfileOpen(false)}
        />
      </div>

      {/* Global Search Modal */}
      <GlobalSearchModal
        isOpen={isSearchOpen}
        onClose={() => setIsSearchOpen(false)}
      />
    </header>
  );
}

export default Topbar;
