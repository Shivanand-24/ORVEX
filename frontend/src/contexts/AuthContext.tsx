import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import {
  apiClient,
  clearAccessToken,
  getAccessToken,
  setAccessToken,
  setUnauthorizedHandler,
  type ApiOrganization,
  type ApiUser,
} from "../services/apiClient";

const ACTIVE_ORG_STORAGE_KEY = "orvex_active_organization_id";

function getStoredActiveOrgId(): string | null {
  try {
    return window.localStorage.getItem(ACTIVE_ORG_STORAGE_KEY);
  } catch {
    return null;
  }
}

function setStoredActiveOrgId(orgId: string | null): void {
  try {
    if (orgId) {
      window.localStorage.setItem(ACTIVE_ORG_STORAGE_KEY, orgId);
    } else {
      window.localStorage.removeItem(ACTIVE_ORG_STORAGE_KEY);
    }
  } catch {
    // ignore storage errors
  }
}

function selectValidatedOrganization(orgs: ApiOrganization[]): ApiOrganization | null {
  if (orgs.length === 0) {
    setStoredActiveOrgId(null);
    return null;
  }
  const storedId = getStoredActiveOrgId();
  if (storedId) {
    const match = orgs.find((org) => org.id === storedId);
    if (match) {
      return match;
    }
  }
  setStoredActiveOrgId(orgs[0].id);
  return orgs[0];
}

export interface AuthContextValue {
  user: ApiUser | null;
  token: string | null;
  organizations: ApiOrganization[];
  activeOrganization: ApiOrganization | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  login: (email: string, password: string) => Promise<void>;
  register: (email: string, fullName: string, password: string) => Promise<void>;
  logout: () => void;
  setActiveOrganization: (org: ApiOrganization | string | null) => void;
  refreshOrganizations: (preferredOrgId?: string) => Promise<ApiOrganization[]>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<ApiUser | null>(null);
  const [token, setToken] = useState<string | null>(() => getAccessToken());
  const [organizations, setOrganizations] = useState<ApiOrganization[]>([]);
  const [activeOrganization, setActiveOrgState] = useState<ApiOrganization | null>(null);
  const [isLoading, setIsLoading] = useState<boolean>(() => Boolean(getAccessToken()));

  const clearSession = useCallback(() => {
    clearAccessToken();
    setStoredActiveOrgId(null);
    setToken(null);
    setUser(null);
    setOrganizations([]);
    setActiveOrgState(null);
  }, []);

  const loadOrganizations = useCallback(async (preferredOrgId?: string): Promise<ApiOrganization[]> => {
    try {
      const orgs = await apiClient.organizations.list();
      setOrganizations(orgs);
      if (preferredOrgId) {
        const match = orgs.find((org) => org.id === preferredOrgId);
        if (match) {
          setStoredActiveOrgId(match.id);
          setActiveOrgState(match);
          return orgs;
        }
      }
      setActiveOrgState(selectValidatedOrganization(orgs));
      return orgs;
    } catch {
      setOrganizations([]);
      setActiveOrgState(null);
      return [];
    }
  }, []);

  const logout = useCallback(() => {
    clearSession();
  }, [clearSession]);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      clearSession();
    });
    return () => {
      setUnauthorizedHandler(null);
    };
  }, [clearSession]);

  useEffect(() => {
    let cancelled = false;

    async function restoreSession() {
      const existingToken = getAccessToken();
      if (!existingToken) {
        if (!cancelled) {
          setIsLoading(false);
        }
        return;
      }

      try {
        const currentUser = await apiClient.auth.me();
        if (cancelled) return;
        setToken(existingToken);
        setUser(currentUser);
        await loadOrganizations();
      } catch {
        if (!cancelled) {
          clearSession();
        }
      } finally {
        if (!cancelled) {
          setIsLoading(false);
        }
      }
    }

    void restoreSession();
    return () => {
      cancelled = true;
    };
  }, [clearSession, loadOrganizations]);

  const login = useCallback(
    async (email: string, password: string): Promise<void> => {
      const tokenResp = await apiClient.auth.login({
        email: email.trim(),
        password,
      });
      setAccessToken(tokenResp.access_token);
      setToken(tokenResp.access_token);

      try {
        const currentUser = await apiClient.auth.me();
        setUser(currentUser);
        await loadOrganizations();
      } catch (err) {
        clearSession();
        throw err;
      }
    },
    [clearSession, loadOrganizations]
  );

  const register = useCallback(
    async (email: string, fullName: string, password: string): Promise<void> => {
      await apiClient.auth.register({
        email: email.trim(),
        full_name: fullName.trim(),
        password,
      });
      await login(email.trim(), password);
    },
    [login]
  );

  const setActiveOrganization = useCallback(
    (orgOrId: ApiOrganization | string | null) => {
      if (orgOrId === null) {
        setStoredActiveOrgId(null);
        setActiveOrgState(null);
        return;
      }
      const targetId = typeof orgOrId === "string" ? orgOrId : orgOrId.id;
      const validated = organizations.find((org) => org.id === targetId) ?? null;
      setStoredActiveOrgId(validated ? validated.id : null);
      setActiveOrgState(validated);
    },
    [organizations]
  );

  const value = useMemo<AuthContextValue>(
    () => ({
      user,
      token,
      organizations,
      activeOrganization,
      isAuthenticated: Boolean(user && token),
      isLoading,
      login,
      register,
      logout,
      setActiveOrganization,
      refreshOrganizations: loadOrganizations,
    }),
    [
      user,
      token,
      organizations,
      activeOrganization,
      isLoading,
      login,
      register,
      logout,
      setActiveOrganization,
      loadOrganizations,
    ]
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used within an AuthProvider.");
  }
  return ctx;
}
