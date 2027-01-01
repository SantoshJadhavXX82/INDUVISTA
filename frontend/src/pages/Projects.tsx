/**
 * Projects page (Multi-Project Phase MP).
 *
 * Manage plant/site projects: create a new (empty) project, rename, archive
 * (soft-delete — config hidden, time-series data retained), and restore.
 * The active project is chosen from the header switcher; this page is the
 * admin surface. Engineer+ for mutations.
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, Building2, Check, Plus, RotateCcw, Pencil } from "lucide-react";

import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { useProject, type Project } from "@/lib/project";
import { toast } from "@/lib/toast";
import { PageHeader } from "@/components/ui/page-header";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ConfirmDialog";

type ProjectListResponse = { active_project_id: number; projects: Project[] };

export default function Projects() {
  const { hasRole } = useAuth();
  const canEdit = hasRole("engineer");
  const { activeProjectId, switchProject, refresh } = useProject();
  const queryClient = useQueryClient();

  const [showArchived, setShowArchived] = useState(false);
  const [creating, setCreating] = useState(false);
  const [newName, setNewName] = useState("");
  const [renaming, setRenaming] = useState<Project | null>(null);
  const [renameVal, setRenameVal] = useState("");
  const [toArchive, setToArchive] = useState<Project | null>(null);

  const q = useQuery({
    queryKey: ["projects", showArchived],
    queryFn: () =>
      api.get<ProjectListResponse>(`/projects?include_archived=${showArchived}`),
  });

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["projects"] });
    void refresh();
  };

  const createMut = useMutation({
    mutationFn: (name: string) => api.post<Project>("/projects", { name }),
    onSuccess: (p) => {
      toast.success(`Project "${p.name}" created`);
      setCreating(false);
      setNewName("");
      invalidate();
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const renameMut = useMutation({
    mutationFn: (v: { id: number; name: string }) =>
      api.patch<Project>(`/projects/${v.id}`, { name: v.name }),
    onSuccess: (p) => {
      toast.success(`Renamed to "${p.name}"`);
      setRenaming(null);
      invalidate();
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const archiveMut = useMutation({
    mutationFn: (id: number) => api.post<Project>(`/projects/${id}/archive`, {}),
    onSuccess: (p) => {
      toast.success(`Project "${p.name}" archived`);
      setToArchive(null);
      invalidate();
    },
    onError: (e: Error) => { toast.error(e.message); setToArchive(null); },
  });

  const restoreMut = useMutation({
    mutationFn: (id: number) => api.post<Project>(`/projects/${id}/restore`, {}),
    onSuccess: (p) => { toast.success(`Project "${p.name}" restored`); invalidate(); },
    onError: (e: Error) => toast.error(e.message),
  });

  const projects = q.data?.projects ?? [];

  return (
    <div className="max-w-3xl">
      <PageHeader
        title="Projects"
        subtitle="Each project is a self-contained plant/site. Switch the active project from the header."
        actions={
          canEdit && (
            <Button size="sm" onClick={() => { setCreating(true); setNewName(""); }}>
              <Plus className="h-4 w-4" /> New project
            </Button>
          )
        }
      />

      <label className="flex items-center gap-2 text-xs mb-3" style={{ color: "var(--text-secondary)" }}>
        <input type="checkbox" checked={showArchived} onChange={(e) => setShowArchived(e.target.checked)} />
        Show archived
      </label>

      {q.isLoading && <div className="text-sm" style={{ color: "var(--text-secondary)" }}>Loading…</div>}
      {q.isError && <div className="text-sm text-destructive">Failed to load projects.</div>}

      <div className="flex flex-col gap-2">
        {projects.map((p) => {
          const isActive = p.id === activeProjectId;
          const archived = p.status === "archived";
          return (
            <div
              key={p.id}
              className="flex items-center gap-3 rounded-lg px-3 py-2.5"
              style={{
                backgroundColor: "var(--bg-elevated)",
                border: "0.5px solid var(--separator)",
                opacity: archived ? 0.6 : 1,
              }}
            >
              <Building2 className="h-5 w-5 shrink-0" style={{ color: "var(--ios-blue)" }} />
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <span className="text-sm font-medium truncate" style={{ color: "var(--text-primary)" }}>
                    {p.name}
                  </span>
                  {p.is_default && (
                    <span className="text-[10px] uppercase tracking-wide" style={{ color: "var(--text-secondary)" }}>default</span>
                  )}
                  {archived && (
                    <span className="text-[10px] uppercase tracking-wide px-1.5 rounded" style={{ backgroundColor: "var(--bg-grouped)", color: "var(--text-secondary)" }}>archived</span>
                  )}
                </div>
                <div className="text-[11px] font-mono" style={{ color: "var(--text-secondary)" }}>{p.code}</div>
              </div>

              {!archived && (
                isActive ? (
                  <span className="flex items-center gap-1 text-xs" style={{ color: "var(--ios-blue)" }}>
                    <Check className="h-4 w-4" /> Active
                  </span>
                ) : (
                  <Button size="sm" variant="outline" onClick={() => void switchProject(p.id)}>
                    Switch
                  </Button>
                )
              )}

              {canEdit && !archived && (
                <button
                  title="Rename"
                  onClick={() => { setRenaming(p); setRenameVal(p.name); }}
                  className="h-8 w-8 inline-flex items-center justify-center rounded-md hover:bg-accent"
                  style={{ color: "var(--text-secondary)" }}
                >
                  <Pencil className="h-4 w-4" />
                </button>
              )}
              {canEdit && !archived && !p.is_default && (
                <button
                  title="Archive"
                  onClick={() => setToArchive(p)}
                  className="h-8 w-8 inline-flex items-center justify-center rounded-md hover:bg-accent"
                  style={{ color: "var(--text-secondary)" }}
                >
                  <Archive className="h-4 w-4" />
                </button>
              )}
              {canEdit && archived && (
                <Button size="sm" variant="outline" onClick={() => restoreMut.mutate(p.id)}>
                  <RotateCcw className="h-4 w-4" /> Restore
                </Button>
              )}
            </div>
          );
        })}
      </div>

      {/* Create dialog */}
      {creating && (
        <ConfirmDialog
          open
          title="New project"
          description={
            <div>
              <p className="mb-2">A new project starts empty — add its networks, devices and tags after switching to it.</p>
              <input
                autoFocus
                className="h-8 text-sm bg-card border border-border rounded px-2 w-full focus:outline-none focus:ring-2 focus:ring-primary"
                placeholder="Project name (e.g. Plant B)"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter" && newName.trim()) createMut.mutate(newName.trim()); }}
              />
            </div>
          }
          confirmLabel="Create"
          busy={createMut.isPending}
          onConfirm={() => newName.trim() && createMut.mutate(newName.trim())}
          onCancel={() => setCreating(false)}
        />
      )}

      {/* Rename dialog */}
      {renaming && (
        <ConfirmDialog
          open
          title={`Rename "${renaming.name}"`}
          description={
            <input
              autoFocus
              className="h-8 text-sm bg-card border border-border rounded px-2 w-full focus:outline-none focus:ring-2 focus:ring-primary"
              value={renameVal}
              onChange={(e) => setRenameVal(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter" && renameVal.trim()) renameMut.mutate({ id: renaming.id, name: renameVal.trim() }); }}
            />
          }
          confirmLabel="Save"
          busy={renameMut.isPending}
          onConfirm={() => renameVal.trim() && renameMut.mutate({ id: renaming.id, name: renameVal.trim() })}
          onCancel={() => setRenaming(null)}
        />
      )}

      {/* Archive confirm */}
      <ConfirmDialog
        open={!!toArchive}
        title={`Archive "${toArchive?.name}"?`}
        description={
          <>Its configuration is hidden and its devices stop being polled.
          All historical data is kept and the project can be restored later.</>
        }
        confirmLabel="Archive"
        severity="warning"
        busy={archiveMut.isPending}
        onConfirm={() => toArchive && archiveMut.mutate(toArchive.id)}
        onCancel={() => setToArchive(null)}
      />
    </div>
  );
}
