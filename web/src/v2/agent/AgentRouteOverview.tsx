import { useId, type ReactNode } from "react";
import { Clock3, Cpu, LibraryBig, Plug2, Puzzle } from "lucide-react";
import { Spinner } from "@nous-research/ui/ui/components/spinner";
import type { CatalogResponse, CronJob, PluginsHubResponse, SkillInfo, ToolsetInfo } from "@/lib/api";
import { useDashboardVersion } from "@/v2/dashboardVersion";
import "./agentRoutes.css";

const screens = {
  models: {
    icon: Cpu, index: "01", title: "Model assignments",
    description: "Set the model for new sessions and choose task-specific overrides.",
  },
  cron: {
    icon: Clock3, index: "02", title: "Scheduled work",
    description: "Review upcoming jobs, inspect the last result, or run a job now.",
  },
  skills: {
    icon: LibraryBig, index: "03", title: "Workspace playbook",
    description: "Browse reusable instructions, manage toolsets, and edit the skills your agent follows.",
  },
  plugins: {
    icon: Puzzle, index: "04", title: "Runtime extensions",
    description: "Manage installed plugins, memory providers, and the context engine.",
  },
  mcp: {
    icon: Plug2, index: "05", title: "Tool connections",
    description: "Manage saved MCP servers. Test a connection to confirm that it is reachable.",
  },
} as const;

type Screen = keyof typeof screens;
type Stat = Readonly<{ label: string; value: string | number }>;

export function AgentRouteOverview({ screen, stats = [] }: { screen: Screen; stats?: readonly Stat[] }) {
  const id = useId();
  const { icon: Icon, index, title, description } = screens[screen];
  return (
    <section className="av2-overview" aria-labelledby={id}>
      <div className="av2-overview-main">
        <span className="av2-overview-icon"><Icon size={22} aria-hidden="true" /></span>
        <div className="av2-overview-copy">
          <span className="av2-overview-index">Agent workspace <span aria-hidden="true">/</span> {index}</span>
          <h2 id={id}>{title}</h2>
          <p>{description}</p>
        </div>
      </div>
      {stats.length > 0 && (
        <dl className="av2-overview-stats">
          {stats.map(({ label, value }) => (
            <div key={label}>
              <dt>{label}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  );
}

export function AgentRouteLoading({ screen, children }: { screen: Screen; children: ReactNode }) {
  return (
    <div data-v2-agent-page={screen}>
      <AgentRouteOverview screen={screen} />
      <div className="av2-loading" role="status">
        {children}
        <span>Loading {screens[screen].title.toLowerCase()}…</span>
      </div>
    </div>
  );
}

export function AgentRouteSurface({ screen, className, children }: {
  screen: Screen;
  className: string;
  children: ReactNode;
}) {
  const version = useDashboardVersion();
  return (
    <div className={className} data-v2-agent-page={version === "v2" ? screen : undefined}>
      {children}
    </div>
  );
}

export function AgentRouteLoadState({ screen, children }: { screen: Screen; children: ReactNode }) {
  const version = useDashboardVersion();
  return version === "v2" ? (
    <AgentRouteLoading screen={screen}><Spinner /></AgentRouteLoading>
  ) : (
    <div className="flex items-center justify-center py-24">{children}</div>
  );
}

export function CronAgentOverview({ jobs, error, stateOf }: {
  jobs: readonly CronJob[];
  error: string | null;
  stateOf: (job: CronJob) => string;
}) {
  const version = useDashboardVersion();
  if (version !== "v2") return null;
  const stats = error ? [] : [
    { label: "Jobs in view", value: jobs.length },
    { label: "Scheduled", value: jobs.filter((job) => stateOf(job) === "scheduled").length },
    { label: "Paused", value: jobs.filter((job) => stateOf(job) === "paused").length },
  ];
  return <AgentRouteOverview screen="cron" stats={stats} />;
}

export function SkillsAgentOverview({ skills, toolsets, error }: {
  skills: readonly SkillInfo[];
  toolsets: readonly ToolsetInfo[];
  error: string | null;
}) {
  const version = useDashboardVersion();
  if (version !== "v2") return null;
  const stats = error ? [] : [
    { label: "Skills", value: skills.length },
    { label: "Enabled", value: skills.filter((skill) => skill.enabled).length },
    { label: "Toolsets", value: toolsets.length },
  ];
  return <AgentRouteOverview screen="skills" stats={stats} />;
}

export function PluginsAgentOverview({ hub, catalog }: {
  hub: PluginsHubResponse | null;
  catalog: CatalogResponse | null;
}) {
  const version = useDashboardVersion();
  if (version !== "v2") return null;
  const stats: Stat[] = [];
  if (hub) stats.push({ label: "Installed", value: hub.plugins.length });
  if (catalog) stats.push({ label: "In catalog", value: catalog.entries.length });
  return <AgentRouteOverview screen="plugins" stats={stats} />;
}
