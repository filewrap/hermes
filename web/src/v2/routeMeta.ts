export type RouteMeta = { group: string; title: string; description: string; family: string }
export const routeMeta: Record<string, RouteMeta> = Object.fromEntries(
  [
    ['/sessions', 'Workspace', 'Sessions', 'Find conversations and inspect their history.', 'history'],
    ['/analytics', 'Observability', 'Analytics', 'Explore measured activity for the selected period.', 'metrics'],
    ['/logs', 'Observability', 'Logs', 'Inspect one log stream at a time.', 'stream'],
    ['/files', 'Workspace', 'Files', 'Navigate workspace entries and read the selected file.', 'files'],
    ['/models', 'Configuration', 'Models', 'Review primary and auxiliary model assignments.', 'catalog'],
    ['/cron', 'Automation', 'Schedules', 'Inspect scheduled work and its delivery settings.', 'schedule'],
    ['/skills', 'Extensions', 'Skills', 'Browse skills, toolsets and their installation state.', 'catalog'],
    ['/plugins', 'Extensions', 'Plugins', 'Inspect extensions, visibility and configuration.', 'catalog'],
    ['/mcp', 'Extensions', 'MCP servers', 'Inspect configured servers and connection details.', 'catalog'],
    ['/channels', 'Connections', 'Channels', 'Review platform connections and setup state.', 'connections'],
    ['/pairing', 'Connections', 'Pairing', 'Review pending requests separately from approved identities.', 'inbox'],
    [
      '/webhooks',
      'Connections',
      'Webhooks',
      'Inspect subscriptions, delivery modes and endpoint state.',
      'connections'
    ],
    ['/config', 'Configuration', 'Configuration', 'Browse settings by section or inspect the source form.', 'settings'],
    ['/env', 'Configuration', 'Keys', 'Inspect credential configuration without displaying secrets.', 'settings'],
    ['/profiles', 'Workspace', 'Profiles', 'Distinguish the selected workspace from the active profile.', 'catalog'],
    ['/profiles/new', 'Workspace', 'Profile builder', 'Review each step before creating a profile.', 'builder'],
    ['/system', 'Operations', 'System', 'Inspect services, then review maintenance actions separately.', 'operations'],
    ['/documentation', 'Reference', 'Documentation', 'Browse the API published by this Hermes server.', 'reader'],
    ['/docs', 'Reference', 'Documentation', 'Read dashboard guidance without leaving the workspace.', 'reader']
  ].map(([path, group, title, description, family]) => [path, { group, title, description, family }])
)
