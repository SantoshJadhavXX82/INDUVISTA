/**
 * Project context (Multi-Project Phase MP frontend).
 *
 * Holds the list of active projects and the currently selected one. The
 * selection is persisted to localStorage (read by the api client on every
 * request as the X-Project-Id header) and to the server
 * (POST /api/projects/active), so it survives refresh and follows the user.
 *
 * Switching projects clears the React Query cache so every page refetches its
 * now project-scoped data.
 */
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
  type ReactNode,
} from "react";
import { useQueryClient } from "@tanstack/react-query";

import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { PROJECT_KEY, getActiveProjectId } from "@/lib/projectKey";

export type Project = {
  id: number;
  code: string;
  name: string;
  description: string | null;
  status: "active" | "archived";
  is_default: boolean;
};

type ProjectListResponse = {
  active_project_id: number;
  projects: Project[];
};

type ProjectContextValue = {
  projects: Project[];
  activeProjectId: number | null;
  activeProject: Project | null;
  loading: boolean;
  switchProject: (id: number) => Promise<void>;
  refresh: () => Promise<void>;
};

const ProjectContext = createContext<ProjectContextValue | null>(null);

function writeStored(id: number) {
  try {
    window.localStorage.setItem(PROJECT_KEY, String(id));
  } catch { /* ignore */ }
}

export function ProjectProvider({ children }: { children: ReactNode }) {
  const { isAuthenticated } = useAuth();
  const queryClient = useQueryClient();
  const [projects, setProjects] = useState<Project[]>([]);
  const [activeProjectId, setActiveProjectId] = useState<number | null>(() => {
    const stored = getActiveProjectId();
    return stored ? Number(stored) : null;
  });
  const [loading, setLoading] = useState(false);

  const refresh = useCallback(async () => {
    if (!isAuthenticated) return;
    setLoading(true);
    try {
      const data = await api.get<ProjectListResponse>("/projects");
      setProjects(data.projects);
      // Trust the server's resolved active project as the source of truth.
      setActiveProjectId(data.active_project_id);
      writeStored(data.active_project_id);
    } finally {
      setLoading(false);
    }
  }, [isAuthenticated]);

  useEffect(() => {
    if (isAuthenticated) void refresh();
    else setProjects([]);
  }, [isAuthenticated, refresh]);

  const switchProject = useCallback(
    async (id: number) => {
      // Persist locally first so the very next request carries the header.
      writeStored(id);
      setActiveProjectId(id);
      try {
        await api.post("/projects/active", { project_id: id });
      } catch { /* server persistence is best-effort; header already set */ }
      // Everything is project-scoped — drop cached data so pages refetch.
      queryClient.clear();
    },
    [queryClient],
  );

  const activeProject =
    projects.find((p) => p.id === activeProjectId) ?? null;

  return (
    <ProjectContext.Provider
      value={{ projects, activeProjectId, activeProject, loading, switchProject, refresh }}
    >
      {children}
    </ProjectContext.Provider>
  );
}

export function useProject(): ProjectContextValue {
  const ctx = useContext(ProjectContext);
  if (!ctx) throw new Error("useProject must be used within <ProjectProvider>");
  return ctx;
}
