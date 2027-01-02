import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type DragEvent as ReactDragEvent,
  type RefObject,
} from "react";
import {
  ArrowUp,
  Download,
  Eye,
  X,
  FileIcon,
  Folder,
  FolderOpen,
  FolderPlus,
  RefreshCw,
  Trash2,
  Unlink,
  Upload,
} from "lucide-react";
import { Badge } from "@nous-research/ui/ui/components/badge";
import { Button } from "@nous-research/ui/ui/components/button";
import { Card, CardContent } from "@nous-research/ui/ui/components/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@nous-research/ui/ui/components/dialog";
import { Input } from "@nous-research/ui/ui/components/input";
import { Spinner } from "@nous-research/ui/ui/components/spinner";
import { Toast } from "@nous-research/ui/ui/components/toast";
import { useToast } from "@nous-research/ui/hooks/use-toast";
import { DeleteConfirmDialog } from "@/components/DeleteConfirmDialog";
import { usePageHeader } from "@/contexts/usePageHeader";
import { api } from "@/lib/api";
import type { ManagedFileEntry, ManagedFilesResponse } from "@/lib/api";
import { PluginSlot } from "@/plugins";
import { useDashboardVersion } from "@/v2/dashboardVersion";
import "@/v2/workspace/workspace.css";
import { errorMessage } from "@/lib/api-error";
import { canPreviewText, decodeTextPreview, MAX_TEXT_PREVIEW_BYTES } from "@/v2/workspace/inspectText";

type FileInspection = {
  folder: string;
  path: string;
  name: string;
  state: "loading" | "text" | "unavailable";
  value?: string;
};

const FILES_LAYOUT = {
  v1: { grid: "contents", path: "", upload: "", directory: "", head: "", parent: "", row: "" },
  v2: {
    grid: "hv2-file-grid",
    path: " hv2-file-path-tools",
    upload: "hv2-file-upload ",
    directory: "hv2-file-directory ",
    head: "hv2-file-row hv2-file-head ",
    parent: "hv2-file-row hv2-file-parent ",
    row: "hv2-file-row ",
  },
};

function inspectionForFolder(
  inspection: FileInspection | null,
  folder: string,
  entries: readonly ManagedFileEntry[] | undefined,
) {
  return inspection?.folder === folder && entries?.some(entry => entry.path === inspection.path)
    ? inspection : null;
}

const DATE_FORMAT = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "short",
});

function joinPath(base: string, name: string): string {
  const cleanName = name.trim().replace(/^[\\/]+/, "");
  if (!cleanName) return base;
  const separator = base.includes("\\") && !base.includes("/") ? "\\" : "/";
  if (!base || base.endsWith("/") || base.endsWith("\\")) return `${base}${cleanName}`;
  return `${base}${separator}${cleanName}`;
}

function formatBytes(size: number | null): string {
  if (size === null) return "-";
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  if (size < 1024 * 1024 * 1024) return `${(size / (1024 * 1024)).toFixed(1)} MB`;
  return `${(size / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

function formatModified(mtime: number | null) {
  return mtime !== null && Number.isFinite(mtime) ? DATE_FORMAT.format(mtime * 1000) : "-";
}

function downloadDataUrl(dataUrl: string, name: string) {
  const link = document.createElement("a");
  link.href = dataUrl;
  link.download = name || "download";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

function displayPath(path: string | null | undefined): string {
  return path?.trim() || "Files";
}

function transferHasFiles(event: ReactDragEvent<HTMLElement>): boolean {
  return Array.from(event.dataTransfer.types).includes("Files");
}

export default function FilesPage() {
  const version = useDashboardVersion();
  const v2 = version === "v2";
  const layout = FILES_LAYOUT[version];
  const [inspection, setInspection] = useState<FileInspection | null>(null);
  const inspectionRequest = useRef(0);
  const inspectionPanel = useRef<HTMLElement | null>(null);
  const { toast, showToast } = useToast();
  const { setAfterTitle, setEnd } = usePageHeader();
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const dragDepthRef = useRef(0);
  const [currentPath, setCurrentPath] = useState<string | undefined>(undefined);
  const [pathInput, setPathInput] = useState("");
  const [listing, setListing] = useState<ManagedFilesResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [draggingFiles, setDraggingFiles] = useState(false);
  const [creating, setCreating] = useState(false);
  const [createDialogOpen, setCreateDialogOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [folderName, setFolderName] = useState("");
  const [pendingDelete, setPendingDelete] = useState<ManagedFileEntry | null>(null);
  const [error, setError] = useState<string | null>(null);

  const activePath = listing?.path ?? currentPath ?? "";
  const canChangePath = listing?.can_change_path ?? false;
  const canUpload = Boolean(activePath) && !uploading;
  const shownInspection = inspectionForFolder(inspection, activePath, listing?.entries);
  const headerPath = displayPath(listing?.locked_root ?? listing?.path ?? currentPath);

  const load = useCallback(
    async (path = currentPath) => {
      setLoading(true);
      setError(null);
      try {
        const result = await api.listFiles(path);
        setListing(result);
        setCurrentPath(result.path);
        setPathInput(result.path);
      } catch (e) {
        setError(errorMessage(e));
      } finally {
        setLoading(false);
      }
    },
    [currentPath],
  );

  useEffect(() => {
    // Existing dashboard data pages fetch from effects; keep this local and explicit
    // until the shared lint profile is updated for async page loaders.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load(currentPath);
  }, [currentPath]); // eslint-disable-line react-hooks/exhaustive-deps

  useLayoutEffect(() => {
    setAfterTitle(
      <Badge tone="outline" className="max-w-[22rem] truncate text-xs" title={headerPath}>
        {headerPath}
      </Badge>,
    );
    setEnd(
      <div className="flex items-center gap-2">
        <Button
          ghost
          size="icon"
          type="button"
          onClick={() => void load()}
          disabled={loading}
          aria-label="Refresh files"
        >
          {loading ? <Spinner /> : <RefreshCw />}
        </Button>
      </div>,
    );
    return () => {
      setAfterTitle(null);
      setEnd(null);
    };
  }, [headerPath, load, loading, setAfterTitle, setEnd]);

  const openDirectory = (entry: ManagedFileEntry) => {
    if (entry.is_directory) {
      setCurrentPath(entry.path);
    }
  };

  const goToPath = async () => {
    const nextPath = pathInput.trim();
    if (!nextPath) {
      showToast("Path required", "error");
      return;
    }
    await load(nextPath);
  };

  const createDirectory = async () => {
    const name = folderName.trim();
    if (!activePath) {
      showToast("Directory unavailable", "error");
      return;
    }
    if (!name) {
      showToast("Folder name required", "error");
      return;
    }
    setCreating(true);
    try {
      await api.createDirectory(joinPath(activePath, name));
      setFolderName("");
      setCreateDialogOpen(false);
      showToast("Folder created", "success");
      await load();
    } catch (e) {
      showToast(`Create failed: ${errorMessage(e)}`, "error");
    } finally {
      setCreating(false);
    }
  };

  const uploadFiles = async (files: FileList | null) => {
    if (!files?.length) return;
    setUploading(true);
    try {
      for (const file of Array.from(files)) {
        await api.uploadFile(joinPath(activePath, file.name), file, true);
      }
      showToast(`${files.length} file${files.length === 1 ? "" : "s"} uploaded`, "success");
      await load();
    } catch (e) {
      showToast(`Upload failed: ${errorMessage(e)}`, "error");
    } finally {
      setUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  };

  const handleDragEnter = (event: ReactDragEvent<HTMLElement>) => {
    if (!canUpload || !transferHasFiles(event)) return;
    event.preventDefault();
    dragDepthRef.current += 1;
    setDraggingFiles(true);
  };

  const handleDragOver = (event: ReactDragEvent<HTMLElement>) => {
    if (!canUpload || !transferHasFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  };

  const handleDragLeave = (event: ReactDragEvent<HTMLElement>) => {
    if (!canUpload || !transferHasFiles(event)) return;
    event.preventDefault();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) {
      setDraggingFiles(false);
    }
  };

  const handleDrop = (event: ReactDragEvent<HTMLElement>) => {
    if (!canUpload) return;
    event.preventDefault();
    dragDepthRef.current = 0;
    setDraggingFiles(false);
    void uploadFiles(event.dataTransfer.files);
  };

  const inspectFile = async (entry: ManagedFileEntry) => {
    if (entry.is_directory || entry.broken_link) return;
    const request = ++inspectionRequest.current;
    const target = { folder: activePath, path: entry.path, name: entry.name };
    const finish = (result: FileInspection) => {
      if (request === inspectionRequest.current) setInspection(result);
    };
    setInspection({ ...target, state: "loading" });
    if (!canPreviewText(entry.mime_type) || entry.size === null || entry.size > MAX_TEXT_PREVIEW_BYTES) {
      finish({ ...target, state: "unavailable", value: "Text preview is unavailable. You can still download this file." });
      return;
    }
    try {
      const result = await api.readFile(entry.path);
      const value = result.size <= MAX_TEXT_PREVIEW_BYTES && canPreviewText(result.mime_type)
        ? decodeTextPreview(result.data_url)
        : null;
      finish(value === null
        ? { ...target, state: "unavailable", value: "This file could not be displayed as UTF-8 text." }
        : { ...target, state: "text", value });
    } catch (e) {
      finish({ ...target, state: "unavailable", value: errorMessage(e) });
    }
  };

  useLayoutEffect(() => {
    if (v2 && shownInspection && window.matchMedia("(max-width: 760px)").matches) {
      const panel = inspectionPanel.current;
      // Move once for this selection; loading completion must not move focus again.
      if (panel?.dataset.focusKey === shownInspection.path) return;
      if (panel) panel.dataset.focusKey = shownInspection.path;
      panel?.focus();
    }
  }, [v2, shownInspection]);

  const downloadFile = async (entry: ManagedFileEntry) => {
    if (entry.is_directory || entry.broken_link) return;
    try {
      const file = await api.readFile(entry.path);
      downloadDataUrl(file.data_url, file.name);
    } catch (e) {
      showToast(`Download failed: ${errorMessage(e)}`, "error");
    }
  };

  const confirmDelete = async () => {
    if (!pendingDelete) return;
    setDeleting(true);
    try {
      await api.deleteFile(pendingDelete.path, pendingDelete.is_directory);
      showToast("Deleted", "success");
      setPendingDelete(null);
      await load();
    } catch (e) {
      showToast(`Delete failed: ${errorMessage(e)}`, "error");
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="flex min-w-0 max-w-full flex-col gap-4">
      <Toast toast={toast} />
      <PluginSlot name="files:top" />
      <input
        ref={fileInputRef}
        type="file"
        multiple
        className="hidden"
        onChange={(event) => void uploadFiles(event.currentTarget.files)}
      />

      <div className={layout.grid}>
        <div className={`flex min-w-0 flex-col gap-3 xl:flex-row xl:items-center xl:justify-between${layout.path}`}>
          {canChangePath ? (
            <form
              className="flex min-w-0 flex-1 items-center gap-2"
              onSubmit={(event) => {
                event.preventDefault();
                void goToPath();
              }}
            >
              <Input
                value={pathInput}
                onChange={(event) => setPathInput(event.target.value)}
                aria-label="Path"
                placeholder="Path"
                className="h-9 min-w-0 flex-1 font-mono"
              />
              <Button type="submit" size="sm" outlined className="uppercase">
                Go
              </Button>
            </form>
          ) : (
            <div className="min-w-0 truncate font-mono text-sm text-text-secondary" title={activePath}>
              {activePath}
            </div>
          )}
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <Button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              disabled={!canUpload}
              size="sm"
              outlined
              className="uppercase"
              prefix={uploading ? <Spinner /> : <Upload />}
            >
              Upload
            </Button>
            <Button
              type="button"
              onClick={() => setCreateDialogOpen(true)}
              disabled={!activePath}
              size="sm"
              outlined
              className="uppercase"
              prefix={<FolderPlus />}
            >
              Create
            </Button>
          </div>
        </div>

        <button
          type="button"
          onClick={() => canUpload && fileInputRef.current?.click()}
          onDragEnter={handleDragEnter}
          onDragOver={handleDragOver}
          onDragLeave={handleDragLeave}
          onDrop={handleDrop}
          disabled={!canUpload}
          aria-label="Upload files"
          className={`${layout.upload}flex min-h-20 w-full min-w-0 items-center justify-between gap-4 border border-dashed px-4 py-3 text-left transition ${
            draggingFiles
              ? "border-primary bg-primary/10 text-foreground"
              : "border-border bg-background/20 text-text-secondary hover:border-text-tertiary hover:bg-background/35"
          } disabled:cursor-not-allowed disabled:opacity-60`}
        >
          <span className="flex min-w-0 items-center gap-3">
            <span className="flex h-9 w-9 shrink-0 items-center justify-center border border-border bg-background/45 text-text-tertiary">
              {uploading ? <Spinner /> : <Upload className="h-4 w-4" />}
            </span>
            <span className="min-w-0">
              <span className="block text-sm font-semibold uppercase tracking-[0.08em] text-foreground">
                {uploading ? "Uploading" : draggingFiles ? "Release to upload" : "Drop files here"}
              </span>
              <span className="block truncate font-mono text-xs text-text-secondary" title={activePath}>
                {activePath || "Loading"}
              </span>
            </span>
          </span>
          <span className="hidden shrink-0 text-xs font-semibold uppercase tracking-[0.08em] text-text-tertiary sm:block">
            Choose files
          </span>
        </button>

        <Card className={`${layout.directory}min-w-0 max-w-full overflow-hidden`}>
          <CardContent className="overflow-x-auto p-0">
            {error && (
              <div className="border-b border-destructive/20 bg-destructive/10 p-3 text-sm text-destructive">
                {error}
              </div>
            )}

            <DirectoryTitle enabled={v2} count={listing?.entries.length} />
            <div className={`${layout.head}grid min-w-[42rem] grid-cols-[minmax(12rem,1fr)_7rem_10rem_5.5rem] items-center gap-3 border-b border-border px-4 py-2 text-xs font-semibold uppercase tracking-[0.08em] text-text-tertiary`}>
              <span>Name</span>
              <span>Size</span>
              <span>Modified</span>
              <span className="text-right">Actions</span>
            </div>

            {listing?.parent && (
              <button
                type="button"
                onClick={() => setCurrentPath(listing.parent ?? undefined)}
                className={`${layout.parent}grid w-full min-w-[42rem] grid-cols-[minmax(12rem,1fr)_7rem_10rem_5.5rem] items-center gap-3 border-b border-border/60 px-4 py-2 text-left text-sm transition hover:bg-background/40`}
              >
                <span className="flex min-w-0 items-center gap-2 font-mono text-text-secondary">
                  <ArrowUp className="h-4 w-4 shrink-0 text-text-tertiary" />
                  ..
                </span>
                <span />
                <span />
                <span />
              </button>
            )}

            {loading && !listing ? (
              <div className="flex items-center justify-center gap-2 py-12 text-sm text-muted-foreground">
                <Spinner />
                Loading files...
              </div>
            ) : listing && listing.entries.length === 0 ? (
              <div className="py-12 text-center text-sm text-muted-foreground">No files</div>
            ) : (
              listing?.entries.map((entry) => (
                <div
                  key={entry.path}
                  className={`${layout.row}grid min-w-[42rem] grid-cols-[minmax(12rem,1fr)_7rem_10rem_5.5rem] items-center gap-3 border-b border-border/60 px-4 py-2 text-sm last:border-b-0 hover:bg-background/35`}
                >
                  <button
                    type="button"
                    onClick={() => (entry.is_directory ? openDirectory(entry) : void downloadFile(entry))}
                    disabled={entry.broken_link}
                    title={entry.broken_link ? "Broken symbolic link" : undefined}
                    aria-label={v2 ? `${entry.is_directory ? "Open" : "Download"} ${entry.name}` : undefined}
                    className="flex min-w-0 items-center gap-2 text-left font-mono text-foreground disabled:cursor-not-allowed disabled:text-text-tertiary"
                  >
                    {entry.is_directory ? (
                      <Folder className="h-4 w-4 shrink-0 text-warning" />
                    ) : entry.broken_link ? (
                      <Unlink className="h-4 w-4 shrink-0 text-destructive" />
                    ) : (
                      <FileIcon className="h-4 w-4 shrink-0 text-text-tertiary" />
                    )}
                    <span className="truncate">{entry.name}</span>
                    {entry.broken_link && (
                      <Badge tone="destructive" className="shrink-0 text-xs">
                        Broken link
                      </Badge>
                    )}
                  </button>
                  <span className="text-xs tabular-nums text-text-secondary">{formatBytes(entry.size)}</span>
                  <span className="truncate text-xs text-text-secondary">
                    {formatModified(entry.mtime)}
                  </span>
                  <span className="flex justify-end gap-1">
                    <PreviewFileAction enabled={v2} entry={entry} inspect={inspectFile} />
                    {!v2 && (entry.is_directory ? (
                      <Button
                        ghost
                        size="icon"
                        type="button"
                        onClick={() => openDirectory(entry)}
                        aria-label={`Open ${entry.name}`}
                      >
                        <FolderOpen />
                      </Button>
                    ) : (
                      <Button
                        ghost
                        size="icon"
                        type="button"
                        onClick={() => void downloadFile(entry)}
                        disabled={entry.broken_link}
                        aria-label={`Download ${entry.name}`}
                      >
                        <Download />
                      </Button>
                    ))}
                    <Button
                      ghost
                      size="icon"
                      type="button"
                      onClick={() => setPendingDelete(entry)}
                      aria-label={`Delete ${entry.name}`}
                      className="text-destructive hover:text-destructive"
                    >
                      <Trash2 />
                    </Button>
                  </span>
                </div>
              ))
            )}
          </CardContent>
        </Card>

        <FilePreviewPanel enabled={v2} inspection={shownInspection} panelRef={inspectionPanel}
          onClose={() => {
                  inspectionRequest.current += 1;
                  setInspection(null);
                  inspectionPanel.current?.removeAttribute("data-focus-key");
                }} />
      </div>
      <PluginSlot name="files:bottom" />

      <Dialog
        open={createDialogOpen}
        onOpenChange={(open) => {
          if (creating) return;
          setCreateDialogOpen(open);
          if (!open) setFolderName("");
        }}
      >
        <DialogContent data-v2-native-surface="" className="max-w-sm">
          <DialogHeader>
            <DialogTitle>Create folder</DialogTitle>
            <DialogDescription>
              Target: {activePath || "Loading"}
            </DialogDescription>
          </DialogHeader>
          <div className="p-4">
            <Input
              autoFocus
              value={folderName}
              onChange={(event) => setFolderName(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") void createDirectory();
              }}
              placeholder="Folder name"
              disabled={creating}
            />
          </div>
          <DialogFooter>
            <Button
              type="button"
              outlined
              onClick={() => {
                setCreateDialogOpen(false);
                setFolderName("");
              }}
              disabled={creating}
            >
              Cancel
            </Button>
            <Button
              type="button"
              onClick={() => void createDirectory()}
              disabled={creating}
              prefix={creating ? <Spinner /> : <FolderPlus />}
            >
              Create
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <DeleteConfirmDialog
        open={Boolean(pendingDelete)}
        loading={deleting}
        onCancel={() => setPendingDelete(null)}
        onConfirm={() => void confirmDelete()}
        title={pendingDelete ? `Delete ${pendingDelete.name}?` : "Delete item?"}
        description={
          pendingDelete?.is_directory
            ? "This removes the folder and everything inside it."
            : "This removes the file."
        }
      />
    </div>
  );
}


interface FilePreviewPanelProps {
  enabled: boolean;
  inspection: FileInspection | null;
  panelRef: RefObject<HTMLElement | null>;
  onClose: () => void;
}

function FilePreviewPanel({ enabled, inspection, panelRef, onClose }: FilePreviewPanelProps) {
  if (!enabled) return null;
  return (
    <section className="hv2-file-inspector" id="hv2-file-inspection" aria-label="File preview" tabIndex={-1} ref={panelRef}>
      <div className="hv2-directory-title">
        <h2>{inspection?.name ?? "File preview"}</h2>
        {inspection && (
          <Button ghost type="button" size="icon" aria-label="Close file preview" onClick={onClose}><X /></Button>
        )}
      </div>
      {!inspection
        ? <p>Choose a file’s preview button to inspect it here. Nothing is opened automatically.</p>
        : inspection.state === "text"
          ? <pre>{inspection.value || "Empty file"}</pre>
          : <p role="status">{inspection.value ?? "Reading file…"}</p>}
    </section>
  );
}


interface PreviewFileActionProps {
  enabled: boolean;
  entry: ManagedFileEntry;
  inspect: (entry: ManagedFileEntry) => Promise<void>;
}

function PreviewFileAction({ enabled, entry, inspect }: PreviewFileActionProps) {
  if (!enabled || entry.is_directory) return null;
  return (
    <Button ghost size="icon" type="button" disabled={entry.broken_link}
      onClick={() => void inspect(entry)}
      aria-label={`Preview ${entry.name}`} aria-controls="hv2-file-inspection">
      <Eye />
    </Button>
  );
}


function DirectoryTitle({ enabled, count }: { enabled: boolean; count?: number }) {
  if (!enabled) return null;
  return <div className="hv2-directory-title"><h2>Directory</h2>{count !== undefined && <span>{count} entries</span>}</div>;
}
