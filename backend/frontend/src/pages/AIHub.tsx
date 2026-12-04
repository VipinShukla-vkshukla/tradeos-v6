"use client";

import React, { useState, useEffect } from 'react';
import { 
  Box, Grid, Paper, Typography, Table, TableBody, TableCell, 
  TableContainer, TableHead, TableRow, Chip, IconButton, 
  Tooltip, Alert, AlertTitle, Button, Dialog, DialogTitle,
  DialogContent, DialogActions, CircularProgress, LinearProgress,
  Tabs, Tab, Card, CardContent, Accordion, AccordionSummary,
  AccordionDetails, Divider, Avatar, Badge, Switch, FormControlLabel,
  TextField, LinearProgress
} from '@mui/material';
import { 
  Refresh as RefreshIcon, Settings as SettingsIcon, 
  Restore as RestoreIcon, Delete as DeleteIcon,
  Warning as WarningIcon, CheckCircle as CheckCircleIcon,
  Error as ErrorIcon, Info as InfoIcon, 
  TrendingUp as TrendingUpIcon, TrendingDown as TrendingDownIcon,
  PlayArrow as PlayArrowIcon, Pause as PauseIcon,
  Speed as SpeedIcon, Memory as MemoryIcon,
  Analytics as AnalyticsIcon, Security as SecurityIcon,
  PlayArrow as PlayArrowIcon, Pause as PauseIcon
} from '@mui/icons-material';

const API_BASE = '/api/ai-hub';

const statusColor = (status: string) => {
  switch (status) {
    case 'healthy': return 'success';
    case 'degraded': return 'warning';
    case 'unhealthy': return 'error';
    case 'disabled': return 'default';
    default: return 'default';
  }
};

const statusIcon = (status: string) => {
  switch (status) {
    case 'healthy': return <CheckCircleIcon color="success" fontSize="small" />;
    case 'degraded': return <WarningIcon color="warning" fontSize="small" />;
    case 'unhealthy': return <ErrorIcon color="error" fontSize="small" />;
    case 'disabled': return <Pause fontSize="small" />;
    default: return <InfoIcon color="default" fontSize="small" />;
  }
};

const decommissionColor = (status: string) => {
  switch (status) {
    case 'REPLACED': return 'success';
    case 'MIGRATING': return 'warning';
    case 'PENDING': return 'info';
    default: return 'default';
  }
};

const formatDate = (dateStr: string | undefined) => {
  if (!dateStr) return 'Never';
  try {
    return new Date(dateStr).toLocaleString();
  } catch {
    return dateStr;
  }
};

const formatDuration = (ms: number) => {
  if (ms < 1000) return `${ms.toFixed(1)}ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
  return `${(ms / 60000).toFixed(1)}m`;
};

const AIHub: React.FC = () => {
  const [data, setData] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedTab, setSelectedTab] = useState(0);
  const [configDialog, setConfigDialog] = useState(false);
  const [configFlags, setConfigFlags] = useState<any>({});
  const [rollbackDialog, setRollbackDialog] = useState(false);
  const [rollbackVersion, setRollbackVersion] = useState('');

  const fetchData = async () => {
    try {
      setLoading(true);
      const response = await fetch('/api/ai-hub/status');
      if (!response.ok) throw new Error('Failed to fetch');
      const data = await response.json();
      setData(data);
      setConfigFlags(data.config_flags || {});
      setError(null);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  const fetchConfigFlags = async () => {
    try {
      const response = await fetch('/api/ai-hub/config-flags');
      if (response.ok) {
        const flags = await response.json();
        setConfigFlags(flags);
      }
    } catch (err) {
      console.error('Failed to fetch config flags:', err);
    }
  };

  const updateConfigFlag = async (key: string, value: boolean) => {
    try {
      const response = await fetch('/api/ai-hub/config-flags', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ [key]: value }),
      });
      if (response.ok) {
        const newFlags = { ...configFlags, [key]: value };
        setConfigFlags(newFlags);
      }
    } catch (err) {
      console.error('Failed to update config flag:', err);
    }
  };

  const triggerRollback = async () => {
    if (!rollbackVersion) return;
    try {
      const response = await fetch(`/api/ai-hub/rollback?version=${rollbackVersion}`, {
        method: 'POST',
      });
      if (response.ok) {
        alert('Rollback successful!');
        fetchData();
        setRollbackDialog(false);
      } else {
        const err = await response.json();
        alert('Rollback failed: ' + err.detail);
      }
    } catch (err: any) {
      alert('Rollback failed: ' + err.message);
    }
  };

  const triggerManualRun = async (agentName: string) => {
    try {
      const response = await fetch(`/api/ai-hub/agents/${agentName}/run`, {
        method: 'POST',
      });
      if (response.ok) {
        fetchData();
      }
    } catch (err) {
      console.error('Manual run failed:', err);
    }
  };

  useEffect(() => {
    fetchData();
    fetchConfigFlags();
    const interval = setInterval(fetchData, 30000);
    return () => clearInterval(interval);
  }, []);

  if (loading) {
    return (
      <Box display="flex" justifyContent="center" alignItems="center" minHeight="400px">
        <CircularProgress size={60} />
      </Box>
    );
  }

  if (error) {
    return (
      <Alert severity="error" sx={{ mb: 2 }}>
        <AlertTitle>Error</AlertTitle>
        {error}
        <Button onClick={fetchData} variant="contained" startIcon={<RefreshIcon />}>
          Retry
        </Button>
      </Alert>
    );
  }

  if (!data) return null;

  const { intelligence, engines, agents, performance, decommission, llm_usage, config_flags } = data;

  return (
    <Box sx={{ p: 3, maxWidth: '1400px', mx: 'auto' }}>
      {/* Header */}
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 3 }}>
        <Box>
          <Typography variant="h4" component="h1" gutterBottom>
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
              <AnalyticsIcon color="primary" fontSize="large" />
              <Typography variant="h4" component="h1" gutterBottom>
                AI Intelligence Hub
              </Typography>
            </Box>
          </Typography>
          <Typography variant="body1" color="text.secondary">
            Version {data.intelligence?.version} • Last Updated: {new Date(data.last_updated).toLocaleString()}
            {' | '}
            <Chip 
              label={data.intelligence?.live_engines + '/' + data.intelligence?.total_engines + ' Engines Live'} 
              color="success" size="small" variant="outlined"
            />
          </Typography>
        </Box>
        <Box sx={{ display: 'flex', gap: 2, alignItems: 'center' }}>
          <Tooltip title="Manual Refresh">
            <IconButton onClick={fetchData} disabled={loading} aria-label="refresh">
              <RefreshIcon />
            </IconButton>
          </Tooltip>
          <Tooltip title="Settings">
            <IconButton onClick={() => setConfigDialog(true)} aria-label="settings">
              <SettingsIcon />
            </IconButton>
          </Tooltip>
        </Box>
      </Box>

      {/* Error Banner */}
      {data.intelligence?.gates_passed !== undefined && data.intelligence.gates_passed < data.intelligence?.total_engines && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          <AlertTitle>Gate Failures Detected</AlertTitle>
          {data.intelligence.gates_passed} of {data.intelligence.total_engines} engines passed validation gates.
        </Alert>
      )}

      {/* Tabs */}
      <Tabs value={selectedTab} onChange={(e, v) => setSelectedTab(v)} sx={{ mb: 3 }}>
        <Tab label="Overview" icon={<AnalyticsIcon />} />
        <Tab label="Engines" icon={<MemoryIcon />} />
        <Tab label="Agents" icon={<SpeedIcon />} />
        <Tab label="Performance" icon={<TrendingUpIcon />} />
        <Tab label="Decommission" icon={<SecurityIcon />} />
        <Tab label="LLM Usage" icon={<AnalyticsIcon />} />
      </Tabs>

      {/* Tab Panels */}
      {selectedTab === 0 && (
        // Overview Tab
        <Grid container spacing={3}>
          {/* Intelligence Summary */}
          <Grid item xs={12} md={6}>
            <Paper elevation={2} sx={{ p: 2, height: '100%' }}>
              <Typography variant="h6" gutterBottom>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <MemoryIcon color="primary" />
                  <Typography variant="h6">Intelligence Summary</Typography>
                </Box>
              </Typography>
              <Divider sx={{ mb: 2 }} />
              <Grid container spacing={2}>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Version</Typography>
                  <Typography variant="h6">{data.intelligence?.version || 2}</Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Last Optimized</Typography>
                  <Typography variant="h6">{data.intelligence?.last_optimized || 'Never'}</Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Live Engines</Typography>
                  <Typography variant="h6" color="success">
                    {data.intelligence?.live_engines}/{data.intelligence?.total_engines}
                  </Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Gates Passed</Typography>
                  <Typography variant="h6">
                    {data.intelligence?.gates_passed}/{data.intelligence?.total_engines}
                  </Typography>
                </Grid>
                <Grid item xs={12}>
                  <Typography variant="body2" color="text.secondary">Last Updated</Typography>
                  <Typography variant="body1">{new Date(data.last_updated).toLocaleString()}</Typography>
                </Grid>
              </Grid>
            </Paper>
          </Grid>

          {/* Performance Attribution */}
          <Grid item xs={12} md={6}>
            <Paper elevation={2} sx={{ p: 2, height: '100%' }}>
              <Typography variant="h6" gutterBottom>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <TrendingUpIcon color="primary" />
                  <Typography variant="h6">Performance (30d)</Typography>
                </Box>
              </Typography>
              <Divider sx={{ mb: 2 }} />
              <Grid container spacing={2}>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Net R (30d)</Typography>
                  <Typography 
                    variant="h5" 
                    color={data.performance?.net_r_30d > 0 ? 'success' : data.performance?.net_r_30d < 0 ? 'error' : 'default'}
                  >
                    {data.performance?.net_r_30d?.toFixed(4) || '0.0000'}
                  </Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Max Drawdown</Typography>
                  <Typography variant="h5" color="error">
                    {data.performance?.max_dd_30d?.toFixed(2) || '0.00'}%
                  </Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Win Rate</Typography>
                  <Typography variant="h5">
                    {(data.performance?.win_rate_30d * 100 || 0).toFixed(1)}%
                  </Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Total Trades</Typography>
                  <Typography variant="h5">
                    {data.performance?.total_trades_30d || 0}
                  </Typography>
                </Grid>
              </Grid>
            </Paper>
          </Grid>

          {/* Agent Health Summary */}
          <Grid item xs={12} md={6}>
            <Paper elevation={2} sx={{ p: 2, height: '100%' }}>
              <Typography variant="h6" gutterBottom>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <SpeedIcon color="primary" />
                  <Typography variant="h6">Agent Fleet Status</Typography>
                </Box>
              </Typography>
              <Divider sx={{ mb: 2 }} />
              <TableContainer>
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell>Agent</TableCell>
                      <TableCell align="center">Status</TableCell>
                      <TableCell align="center">Last Run</TableCell>
                      <TableCell align="center">Success Rate</TableCell>
                      <TableCell align="center">Avg Duration</TableCell>
                      <TableCell align="center">Actions</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {Object.entries(data.agents || {}).map(([name, agent]) => (
                      <TableRow key={name}>
                        <TableCell>
                          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                            <Avatar sx={{ width: 24, height: 24, bgcolor: 'primary.main', color: 'white' }}>
                              {name.charAt(0).toUpperCase()}
                            </Avatar>
                            <Typography variant="body2">{name.replace('_', ' ')}</Typography>
                          </Box>
                        </TableCell>
                        <TableCell align="center">
                          <Chip 
                            label={agent.status} 
                            color={agent.status as any} 
                            size="small" 
                            icon={agent.status === 'healthy' ? <CheckCircleIcon fontSize="small" /> : agent.status === 'degraded' ? <WarningIcon fontSize="small" /> : <ErrorIcon fontSize="small" />}
                          />
                        </TableCell>
                        <TableCell align="center">
                          <Typography variant="body2">{formatDate(agent.last_run)}</Typography>
                        </TableCell>
                        <TableCell align="center">
                          <Typography variant="body2">
                            {agent.total_runs > 0 
                              ? ((agent.total_successes / agent.total_runs) * 100).toFixed(1) + '%' 
                              : 'N/A'}
                          </Typography>
                        </TableCell>
                        <TableCell align="center">
                          <Typography variant="body2">{formatDuration(agent.avg_duration_ms)}</Typography>
                        </TableCell>
                        <TableCell align="center">
                          <Tooltip title="Run Now">
                            <IconButton 
                              size="small" 
                              onClick={() => triggerManualRun(agent.agent_name)}
                              disabled={data.config_flags?.engine_intelligence_enabled !== true}
                            >
                              <PlayArrowIcon fontSize="small" />
                            </IconButton>
                          </Tooltip>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </TableContainer>
            </Paper>
          </Grid>

          {/* LLM Usage */}
          <Grid item xs={12} md={6}>
            <Paper elevation={2} sx={{ p: 2, height: '100%' }}>
              <Typography variant="h6" gutterBottom>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <AnalyticsIcon color="primary" />
                  <Typography variant="h6">LLM Usage (This Month)</Typography>
                </Box>
              </Typography>
              <Divider sx={{ mb: 2 }} />
              <Grid container spacing={2}>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Total Calls</Typography>
                  <Typography variant="h5">{data.llm_usage?.total_calls || 0}</Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Cost</Typography>
                  <Typography variant="h5" color="success">${(data.llm_usage?.cost_usd || 0).toFixed(4)}</Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Budget Used</Typography>
                  <Typography variant="h5">
                    {(data.llm_usage?.budget_used_pct || 0).toFixed(1)}%
                  </Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Avg Latency</Typography>
                  <Typography variant="h5">{formatDuration((data.llm_usage?.avg_latency_ms || 0) * 1000000)}</Typography>
                </Grid>
              </Grid>
              <Divider sx={{ my: 2 }} />
              <Typography variant="body2" color="text.secondary" gutterBottom>By Model</Typography>
              <TableContainer>
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell>Model</TableCell>
                      <TableCell align="right">Calls</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {Object.entries(data.llm_usage?.by_model || {}).map(([model, calls]) => (
                      <TableRow key={model}>
                        <TableCell>
                          <Typography variant="body2">{model}</Typography>
                        </TableCell>
                        <TableCell align="right">
                          <Typography variant="body2">{calls}</Typography>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </TableContainer>
            </Paper>
          </Grid>
        </Grid>
      )}

      {selectedTab === 1 && (
        // Engines Tab
        <Grid container spacing={3}>
          {Object.entries(data.engines || {}).map(([engine, eng]) => (
            <Grid item xs={12} md={6} lg={4} key={engine}>
              <Paper elevation={2} sx={{ p: 2, height: '100%' }}>
                <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', mb: 2 }}>
                  <Box>
                    <Typography variant="h6" component="h2">{engine}</Typography>
                    <Chip 
                      label={eng.lifecycle} 
                      color={eng.lifecycle === 'LIVE' ? 'success' : eng.lifecycle === 'SHADOW' ? 'warning' : eng.lifecycle === 'QUARANTINED' ? 'error' : 'default'} 
                      size="small"
                    />
                  </Box>
                  <Chip 
                    label={eng.framework || 'UNKNOWN'} 
                    color="primary" 
                    variant="outlined" 
                    size="small"
                  />
                </Box>
                <Divider sx={{ mb: 2 }} />
                
                <Typography variant="body2" color="text.secondary" gutterBottom>Regime Weights</Typography>
                <Grid container spacing={1}>
                  {Object.entries(eng.regime_weights || {}).map(([regime, weight]) => (
                    <Grid item xs={6} key={regime}>
                      <Typography variant="body2">{regime}</Typography>
                      <Typography variant="body2" fontWeight={weight !== 1 ? 600 : 400} color={weight > 1 ? 'success.main' : weight < 1 ? 'error.main' : 'inherit'}>
                        {Number(weight).toFixed(2)}x
                      </Typography>
                    </Grid>
                  ))}
                </Grid>
                <Divider sx={{ my: 2 }} />
                
                <Grid container spacing={2}>
                  <Grid item xs={6}>
                    <Typography variant="body2" color="text.secondary">Net R (30d)</Typography>
                    <Typography variant="h6" color={eng.performance?.net_r_30d > 0 ? 'success' : 'error'}>
                      {eng.performance?.net_r_30d?.toFixed(4) || 'N/A'}
                    </Typography>
                  </Grid>
                  <Grid item xs={6}>
                    <Typography variant="body2" color="text.secondary">Win Rate</Typography>
                    <Typography variant="h6">
                      {(eng.performance?.win_rate_30d * 100 || 0).toFixed(1)}%
                    </Typography>
                  </Grid>
                  <Grid item xs={6}>
                    <Typography variant="body2" color="text.secondary">Trades (30d)</Typography>
                    <Typography variant="h6">{eng.performance?.trades_30d || 0}</Typography>
                  </Grid>
                  <Grid item xs={6}>
                    <Typography variant="body2" color="text.secondary">Max DD</Typography>
                    <Typography variant="h6" color="error">
                      {eng.performance?.max_dd_30d?.toFixed(2) || '0'}%
                    </Typography>
                  </Grid>
                </Grid>
                
                {eng.exit_policy && (
                  <>
                    <Divider sx={{ my: 2 }} />
                    <Typography variant="body2" color="text.secondary" gutterBottom>Exit Policy</Typography>
                    <Grid container spacing={1}>
                      {Object.entries(eng.exit_policy || {}).map(([k, v]) => (
                        <Grid item xs={6} key={k}>
                          <Typography variant="body2">{k}</Typography>
                          <Typography variant="body2" fontWeight={500}>{JSON.stringify(v)}</Typography>
                        </Grid>
                      ))}
                    </Grid>
                  </>
                </Grid>
              </Paper>
            </Grid>
          ))}
        </Grid>
      )}

      {selectedTab === 2 && (
        // Agents Tab
        <Grid container spacing={3}>
          {Object.entries(data.agents || {}).map(([name, agent]) => (
            <Grid item xs={12} md={6} lg={4} key={name}>
              <Paper elevation={2} sx={{ p: 2, height: '100%' }}>
                <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 2 }}>
                  <Box>
                    <Typography variant="h6">{name.replace('_', ' ')}</Typography>
                    <Chip 
                      label={agent.status} 
                      color={agent.status as any} 
                      size="small" 
                      icon={agent.status === 'healthy' ? <CheckCircleIcon fontSize="small" /> : agent.status === 'degraded' ? <WarningIcon fontSize="small" /> : <ErrorIcon fontSize="small" />}
                    />
                  </Box>
                  
                  <Divider sx={{ mb: 2 }} />
                  
                  <Grid container spacing={2}>
                    <Grid item xs={6}>
                      <Typography variant="body2" color="text.secondary">Total Runs</Typography>
                      <Typography variant="h6">{agent.total_runs}</Typography>
                    </Grid>
                    <Grid item xs={6}>
                      <Typography variant="body2" color="text.secondary">Successes</Typography>
                      <Typography variant="h6">{agent.total_successes}</Typography>
                    </Grid>
                    <Grid item xs={6}>
                      <Typography variant="body2" color="text.secondary">Failures</Typography>
                      <Typography variant="h6" color="error">{agent.consecutive_failures}</Typography>
                    </Grid>
                    <Grid item xs={6}>
                      <Typography variant="body2" color="text.secondary">Success Rate</Typography>
                      <Typography variant="h6">
                        {agent.total_runs > 0 
                          ? ((agent.total_successes / agent.total_runs) * 100).toFixed(1) + '%' 
                          : 'N/A'}
                      </Typography>
                    </Grid>
                    <Grid item xs={6}>
                      <Typography variant="body2" color="text.secondary">Avg Duration</Typography>
                      <Typography variant="h6">{formatDuration(agent.avg_duration_ms)}</Typography>
                    </Grid>
                    <Grid item xs={6}>
                      <Typography variant="body2" color="text.secondary">Last Run</Typography>
                      <Typography variant="body2">{formatDate(agent.last_run)}</Typography>
                    </Grid>
                    <Grid item xs={6}>
                      <Typography variant="body2" color="text.secondary">Last Success</Typography>
                      <Typography variant="body2">{formatDate(agent.last_success)}</Typography>
                    </Grid>
                    <Grid item xs={6}>
                      <Typography variant="body2" color="text.secondary">Last Error</Typography>
                      <Typography variant="body2" color="error">{agent.last_error || 'None'}</Typography>
                    </Grid>
                  </Grid>
                  
                  <Divider sx={{ my: 2 }} />
                  <Button 
                    variant="outlined" 
                    startIcon={<PlayArrowIcon />} 
                    onClick={() => triggerManualRun(agent.agent_name)}
                    disabled={!data.config_flags?.engine_intelligence_enabled}
                    fullWidth
                  >
                    Run Now
                  </Button>
                </Paper>
              </Grid>
            ))}
          </Grid>
        </Grid>
      )}

      {selectedTab === 3 && (
        // Performance Tab
        <Grid container spacing={3}>
          {/* Summary Cards */}
          <Grid item xs={12} md={3}>
            <Paper elevation={2} sx={{ p: 2, textAlign: 'center' }}>
              <Typography variant="body2" color="text.secondary">Net R (30d)</Typography>
              <Typography 
                variant="h3" 
                color={data.performance?.net_r_30d > 0 ? 'success' : data.performance?.net_r_30d < 0 ? 'error' : 'default'}
              >
                {data.performance?.net_r_30d?.toFixed(4) || '0.0000'}
              </Typography>
            </Paper>
          </Grid>
          <Grid item xs={12} md={3}>
            <Paper elevation={2} sx={{ p: 2, textAlign: 'center' }}>
              <Typography variant="body2" color="text.secondary">Max Drawdown</Typography>
              <Typography variant="h3" color="error">
                {data.performance?.max_dd_30d?.toFixed(2) || '0.00'}%
              </Typography>
            </Paper>
          </Grid>
          <Grid item xs={12} md={3}>
            <Paper elevation={2} sx={{ p: 2, textAlign: 'center' }}>
              <Typography variant="body2" color="text.secondary">Win Rate</Typography>
              <Typography variant="h3">
                {(data.performance?.win_rate_30d * 100 || 0).toFixed(1)}%
              </Typography>
            </Paper>
          </Grid>
          <Grid item xs={12} md={3}>
            <Paper elevation={2} sx={{ p: 2, textAlign: 'center' }}>
              <Typography variant="body2" color="text.secondary">Total Trades</Typography>
              <Typography variant="h3">{data.performance?.total_trades_30d || 0}</Typography>
            </Paper>
          </Grid>

          {/* By Agent */}
          <Grid item xs={12} md={6}>
            <Paper elevation={2} sx={{ p: 2 }}>
              <Typography variant="h6" gutterBottom>Performance by Agent (30d)</Typography>
              <TableContainer>
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell>Agent</TableCell>
                      <TableCell align="right">Avg Net R</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {Object.entries(data.performance?.by_agent || {}).map(([agent, netR]) => (
                      <TableRow key={agent}>
                        <TableCell>
                          <Typography variant="body2">{agent}</Typography>
                        </TableCell>
                        <TableCell align="right">
                          <Typography 
                            variant="body2" 
                            color={netR > 0 ? 'success' : netR < 0 ? 'error' : 'default'}
                          >
                            {Number(netR).toFixed(4)}
                          </Typography>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </TableContainer>
            </Paper>
          </Grid>

          <Grid item xs={12} md={6}>
            <Paper elevation={2} sx={{ p: 2 }}>
              <Typography variant="h6" gutterBottom>Performance by Engine (30d)</Typography>
              <TableContainer>
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell>Engine</TableCell>
                      <TableCell align="right">Avg Net R</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {Object.entries(data.performance?.by_engine || {}).map(([engine, netR]) => (
                      <TableRow key={engine}>
                        <TableCell>
                          <Typography variant="body2">{engine}</Typography>
                        </TableCell>
                        <TableCell align="right">
                          <Typography 
                            variant="body2" 
                            color={netR > 0 ? 'success' : netR < 0 ? 'error' : 'default'}
                          >
                            {Number(netR).toFixed(4)}
                          </Typography>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </TableContainer>
            </Paper>
          </Grid>

          {/* Recent Decisions */}
          <Grid item xs={12}>
            <Paper elevation={2} sx={{ p: 2 }}>
              <Typography variant="h6" gutterBottom>Recent Coordinator Decisions</Typography>
              {data.intelligence?.recent_decisions?.length > 0 ? (
                <TableContainer>
                  <Table size="small">
                    <TableHead>
                      <TableRow>
                        <TableCell>Engine</TableCell>
                        <TableCell>Action</TableCell>
                        <TableCell>Reason</TableCell>
                        <TableCell>Net R Improvement</TableCell>
                        <TableCell>Confidence</TableCell>
                        <TableCell>Applied At</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {data.intelligence?.recent_decisions?.map((d: any) => (
                        <TableRow key={d.engine + d.applied_at}>
                          <TableCell>
                            <Typography variant="body2">{d.engine}</Typography>
                          </TableCell>
                          <TableCell>
                            <Chip 
                              label={d.action} 
                              color={d.action === 'APPLY' ? 'success' : d.action === 'REJECT' ? 'error' : 'warning'} 
                              size="small"
                            />
                          </TableCell>
                          <TableCell>
                            <Typography variant="body2" sx={{ maxWidth: 300, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                              {d.reason}
                            </Typography>
                          </TableCell>
                          <TableCell>
                            <Typography 
                              variant="body2" 
                              color={d.net_r_improvement > 0 ? 'success' : d.net_r_improvement < 0 ? 'error' : 'default'}
                            >
                              {Number(d.net_r_improvement || 0).toFixed(4)}
                            </Typography>
                          </TableCell>
                          <TableCell>
                            <Typography variant="body2">
                              {(d.confidence * 100).toFixed(0)}%
                            </Typography>
                          </TableCell>
                          <TableCell>
                            <Typography variant="body2">{formatDate(d.applied_at)}</Typography>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </TableContainer>
              ) : (
                <Typography variant="body1" color="text.secondary" align="center" sx={{ py: 4 }}>
                  No decisions yet
                </Typography>
              )}
            </Paper>
          </Grid>
        </Grid>
      )}

      {selectedTab === 4 && (
        // Decommission Tab
        <Grid container spacing={3}>
          {data.decommission?.map((item: any) => (
            <Grid item xs={12} md={6} lg={4} key={item.system}>
              <Paper elevation={2} sx={{ p: 2, height: '100%' }}>
                <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', mb: 2 }}>
                  <Typography variant="h6" component="h2">{item.system}</Typography>
                  <Chip 
                    label={item.status} 
                    color={decommissionColor(item.status) as any} 
                    size="small"
                  />
                </Box>
                <Divider sx={{ mb: 2 }} />
                <Grid container spacing={2}>
                  <Grid item xs={6}>
                    <Typography variant="body2" color="text.secondary">Target Date</Typography>
                    <Typography variant="body1">{item.target_date}</Typography>
                  </Grid>
                  <Grid item xs={6}>
                    <Typography variant="body2" color="text.secondary">Progress</Typography>
                    <Typography variant="body1" fontWeight={600}>{item.progress_pct}%</Typography>
                  </Grid>
                </Grid>
                <Divider sx={{ my: 2 }} />
                <LinearProgress 
                  variant="determinate" 
                  value={item.progress_pct} 
                  color={decommissionColor(item.status) as any}
                  sx={{ height: 8, borderRadius: 4 }}
                />
              </Paper>
            </Grid>
          ))}
        </Grid>
      )}

      {selectedTab === 5 && (
        // LLM Usage Tab
        <Grid container spacing={3}>
          <Grid item xs={12} md={6}>
            <Paper elevation={2} sx={{ p: 2 }}>
              <Typography variant="h6" gutterBottom>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <AnalyticsIcon color="primary" />
                  <Typography variant="h6">LLM Usage (This Month)</Typography>
                </Box>
              </Typography>
              <Divider sx={{ mb: 2 }} />
              <Grid container spacing={2}>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Total Calls</Typography>
                  <Typography variant="h4">{data.llm_usage?.total_calls || 0}</Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Cost</Typography>
                  <Typography variant="h4" color="success">${(data.llm_usage?.cost_usd || 0).toFixed(4)}</Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Budget</Typography>
                  <Typography variant="h4">${(data.llm_usage?.budget_usd || 10).toFixed(2)}</Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Budget Used</Typography>
                  <Typography variant="h4" color={(data.llm_usage?.budget_used_pct || 0) > 80 ? 'error' : 'default'}>
                    {(data.llm_usage?.budget_used_pct || 0).toFixed(1)}%
                  </Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Avg Latency</Typography>
                  <Typography variant="h4">{formatDuration((data.llm_usage?.avg_latency_ms || 0) * 1000000)}</Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="body2" color="text.secondary">Tier Distribution</Typography>
                  <Typography variant="h4">
                    Free: {data.llm_usage?.by_tier?.free || 0} | Cheap: {data.llm_usage?.by_tier?.cheap || 0}
                  </Typography>
                </Grid>
              </Grid>
            </Paper>
          </Grid>

          <Grid item xs={12} md={6}>
            <Paper elevation={2} sx={{ p: 2 }}>
              <Typography variant="h6" gutterBottom>By Model</Typography>
              <TableContainer>
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell>Model</TableCell>
                      <TableCell align="right">Calls</TableCell>
                      <TableCell align="right">Tier</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {Object.entries(data.llm_usage?.by_model || {}).map(([model, calls]) => {
                      const tier = model.includes(':free') ? 'Free' : 'Cheap';
                      return (
                        <TableRow key={model}>
                          <TableCell>
                            <Typography variant="body2">{model}</Typography>
                          </TableCell>
                          <TableCell align="right">
                            <Typography variant="body2">{calls}</Typography>
                          </TableCell>
                          <TableCell align="right">
                            <Chip label={tier} color={tier === 'Free' ? 'success' : 'warning'} size="small" variant="outlined" />
                          </TableCell>
                        </TableRow>
                      ))}
                  </TableBody>
                </Table>
              </TableContainer>
            </Paper>
          </Grid>

          <Grid item xs={12}>
            <Paper elevation={2} sx={{ p: 2 }}>
              <Typography variant="h6" gutterBottom>Budget Overview</Typography>
              <Divider sx={{ mb: 2 }} />
              <Grid container spacing={2}>
                <Grid item xs={6} md={3}>
                  <Typography variant="body2" color="text.secondary">Monthly Budget</Typography>
                  <Typography variant="h5">${(data.llm_usage?.budget_usd || 10).toFixed(2)}</Typography>
                </Grid>
                <Grid item xs={6} md={3}>
                  <Typography variant="body2" color="text.secondary">Spent</Typography>
                  <Typography variant="h5" color="success">${(data.llm_usage?.cost_usd || 0).toFixed(4)}</Typography>
                </Grid>
                <Grid item xs={6} md={3}>
                  <Typography variant="body2" color="text.secondary">Remaining</Typography>
                  <Typography variant="h5" color={(data.llm_usage?.budget_usd || 10) - (data.llm_usage?.cost_usd || 0) < 1 ? 'error' : 'default'}>
                    ${((data.llm_usage?.budget_usd || 10) - (data.llm_usage?.cost_usd || 0)).toFixed(4)}
                  </Typography>
                </Grid>
                <Grid item xs={6} md={3}>
                  <Typography variant="body2" color="text.secondary">Usage</Typography>
                  <LinearProgress 
                    variant="determinate" 
                    value={data.llm_usage?.budget_used_pct || 0} 
                    color={(data.llm_usage?.budget_used_pct || 0) > 80 ? 'error' : 'primary'}
                    sx={{ height: 8, mt: 1 }
                  />
                </Grid>
              </Grid>
            </Paper>
          </Grid>
        </Grid>
      )}

      {/* Config Dialog */}
      <Dialog open={configDialog} onClose={() => setConfigDialog(false)} maxWidth="md" fullWidth>
        <DialogTitle>
          <Box sx={{ display: 'flex', justifyContent: 'space-between', width: '100%' }}>
            <Typography variant="h6">Intelligence Configuration</Typography>
            <Tooltip title="Master kill switch for all intelligence">
              <FormControlLabel
                control={
                  <Switch 
                    checked={config_flags.engine_intelligence_enabled} 
                    onChange={(e) => updateConfigFlag('engine_intelligence_enabled', e.target.checked)}
                    color="primary"
                  />
                }
                label="Engine Intelligence Enabled"
              </Tooltip>
            </FormControlLabel>
          </DialogTitle>
          <DialogContent>
            <Box sx={{ p: 2 }}>
              <Typography variant="h6" gutterBottom>Intelligence Modules</Typography>
              <Grid container spacing={2}>
                {Object.entries(config_flags).filter(([k]) => k.startsWith('use_intelligence_')).map(([key, value]) => (
                  <Grid item xs={12} md={6} key={key}>
                    <FormControlLabel
                      control={
                        <Switch 
                          checked={value} 
                          onChange={(e) => updateConfigFlag(key, e.target.checked)}
                          disabled={!config_flags.engine_intelligence_enabled}
                        />
                      }
                      label={key.replace('use_intelligence_', '').replace('_', ' ').toUpperCase()}
                    </FormControlLabel>
                  ))}
              </Grid>
              <Divider sx={{ my: 2 }} />
              <Typography variant="h6" gutterBottom>Individual Agents</Typography>
              <Grid container spacing={2}>
                {Object.entries(config_flags).filter(([k]) => k.endsWith('_enabled') && !k.startsWith('use_intelligence_') && k !== 'engine_intelligence_enabled').map(([key, value]) => (
                  <Grid item xs={12} md={6} key={key}>
                    <FormControlLabel
                      control={
                        <Switch 
                          checked={value} 
                          onChange={(e) => updateConfigFlag(key, e.target.checked)}
                          disabled={!config_flags.engine_intelligence_enabled}
                        />
                      }
                      label={key.replace('_enabled', '').replace('_', ' ').toUpperCase()}
                    </FormControlLabel>
                  ))}
              </Grid>
            </Box>
          </DialogContent>
          <DialogActions>
            <Button onClick={() => setConfigDialog(false)}>Close</Button>
          </DialogActions>
        </Dialog>

        {/* Rollback Dialog */}
        <Dialog open={rollbackDialog} onClose={() => setRollbackDialog(false)} maxWidth="sm" fullWidth>
          <DialogTitle>Rollback Intelligence Version</DialogTitle>
          <DialogContent>
            <Typography variant="body1" gutterBottom>
              Enter the version number to rollback to. This will restore ENGINE_INTELLIGENCE_v2 to that version.
            </Typography>
            <TextField
              label="Version"
              type="number"
              value={rollbackVersion}
              onChange={(e) => setRollbackVersion(e.target.value)}
              fullWidth
              margin="normal"
              inputProps={{ min: 1 }}
            />
          </DialogContent>
          <DialogActions>
            <Button onClick={() => setRollbackDialog(false)}>Cancel</Button>
            <Button variant="contained" color="error" onClick={triggerRollback}>
              <RestoreIcon fontSize="small" /> Rollback
            </Button>
          </DialogActions>
        </Dialog>
      </Box>
    );
  };

export default AIHub;