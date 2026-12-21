import { useEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";
import { LogOut, Settings, Shield, User, Building2 } from "lucide-react";
import { useAuth } from "../../contexts/AuthContext";
import { toastService } from "../../services/toastService";

type ProfileMenuProps = {
  isOpen: boolean;
  onClose: () => void;
};

function getUserInitials(fullName?: string | null): string {
  const cleaned = (fullName ?? "").trim();
  if (!cleaned) return "U";
  const parts = cleaned.split(/\s+/);
  if (parts.length === 1) return parts[0].slice(0, 1).toUpperCase();
  return `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase();
}

function ProfileMenu({ isOpen, onClose }: ProfileMenuProps) {
  const menuRef = useRef<HTMLDivElement>(null);
  const navigate = useNavigate();
  const { user, activeOrganization, logout } = useAuth();

  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        onClose();
      }
    };
    if (isOpen) {
      document.addEventListener("mousedown", handleClickOutside);
    }
    return () => document.removeEventListener("mousedown", handleClickOutside);
  }, [isOpen, onClose]);

  if (!isOpen) return null;

  const handleNavigateSettings = () => {
    navigate("/settings");
    onClose();
  };

  const handleSignOut = () => {
    logout();
    onClose();
    toastService.show("Signed Out", "Your session has been ended.", "info");
    navigate("/login", { replace: true });
  };

  return (
    <div className="profile-dropdown-menu" ref={menuRef} aria-label="Profile Menu">
      <div className="profile-menu-header">
        <div className="profile-menu-avatar">{getUserInitials(user?.full_name)}</div>
        <div>
          <strong>{user?.full_name || "User"}</strong>
          <span>{user?.email || ""}</span>
          <span className="profile-menu-badge">
            {activeOrganization?.name || "No workspace"}
          </span>
        </div>
      </div>

      <div className="profile-menu-section">
        <button className="profile-menu-item" type="button" onClick={handleNavigateSettings}>
          <User size={15} />
          <span>Account Profile</span>
        </button>

        <button className="profile-menu-item" type="button" onClick={handleNavigateSettings}>
          <Building2 size={15} />
          <span>Workspace Info</span>
        </button>

        <button className="profile-menu-item" type="button" onClick={handleNavigateSettings}>
          <Settings size={15} />
          <span>Platform Settings</span>
        </button>

        <button className="profile-menu-item" type="button" onClick={handleNavigateSettings}>
          <Shield size={15} />
          <span>Security & Compliance</span>
        </button>
      </div>

      <div className="profile-menu-footer">
        <button className="profile-menu-item sign-out" type="button" onClick={handleSignOut}>
          <LogOut size={15} />
          <span>Sign Out</span>
        </button>
      </div>
    </div>
  );
}

export default ProfileMenu;
