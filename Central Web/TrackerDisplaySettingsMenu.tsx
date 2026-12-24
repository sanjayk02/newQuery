import React, { useState } from 'react';
import { Box, Button, ButtonBase, Checkbox, Collapse, Drawer, FormControlLabel, Divider, Typography } from '@material-ui/core';
import { makeStyles } from '@material-ui/core/styles';
import ExpandMoreIcon from '@material-ui/icons/ExpandMore';
import SettingsIcon from '@material-ui/icons/Settings';
import { DisplayColumn } from './displaySettingsApi';

const useStyles = makeStyles(theme => ({
  checkbox: { padding: theme.spacing(0.5) },
  column: { margin: 0, minHeight: 28 },
  columnLabel: { fontSize: theme.typography.pxToRem(13) },
  phaseButton: {
    flex: 1,
    minHeight: 32,
    justifyContent: 'space-between',
    padding: theme.spacing(0, 1),
    fontSize: theme.typography.pxToRem(13),
    fontWeight: theme.typography.fontWeightMedium,
    '&:focus-visible': { outline: '2px solid currentColor', outlineOffset: -2 },
  },
  collapsedArrow: { transform: 'rotate(-90deg)' },
}));

type Props = {
  columns: DisplayColumn[]; visible: string[]; saved: string[]; fixedCount: number;
  onChange: (ids: string[]) => void; onSave: () => Promise<void>; onRetry: () => void;
  ready: boolean; hasSaved: boolean; saving: boolean; error: string;
};

const TrackerDisplaySettingsMenu: React.FC<Props> = ({ columns, visible, saved, fixedCount, onChange, onSave, onRetry, ready, hasSaved, saving, error }) => {
  const classes = useStyles();
  const [open, setOpen] = useState(false);
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(() => new Set());
  const chosen = new Set(visible);
  const groups = Array.from(new Set<string>(columns.map(column => column.phase || 'Other')));
  const dirty = JSON.stringify(visible) !== JSON.stringify(saved);
  const toggleExpanded = (group: string) => {
    setExpandedGroups(previous => {
      const next = new Set(previous);
      if (next.has(group)) next.delete(group);
      else next.add(group);
      return next;
    });
  };
  const toggle = (items: DisplayColumn[]) => {
    const next = new Set(visible), all = items.every(column => chosen.has(column.id));
    items.forEach(column => { if (all) next.delete(column.id); else next.add(column.id); });
    onChange(Array.from(next));
  };
  return <>
    <Button variant="contained" color="primary" startIcon={<SettingsIcon />} onClick={() => setOpen(true)} style={{ marginRight: 8 }}>
      Settings ({visible.length + fixedCount})
    </Button>
    <Drawer anchor="right" open={open} onClose={() => setOpen(false)} PaperProps={{ style: { width: 340, maxWidth: '100vw' } }}>
      <Box display="flex" flexDirection="column" height="100%" minHeight={0}>
        <Box p={1.5}><Typography variant="subtitle1" component="h2">Project display settings</Typography>
          <Typography variant="caption" color="textSecondary">Saved settings apply to everyone in this project.</Typography>
        </Box>
        <Divider />
        <Box flex={1} overflow="auto" px={1.5}>
          {!ready && !error && <Typography variant="body2">Loading project settings…</Typography>}
          {error && <><Typography variant="body2" color="error" role="alert">{error}</Typography>{!ready && <Button size="small" onClick={onRetry}>Retry</Button>}</>}
          {ready && groups.map(group => {
            const items = columns.filter(column => (column.phase || 'Other') === group);
            const selected = items.filter(column => chosen.has(column.id)).length;
            const expanded = expandedGroups.has(group);
            const phaseLabel = group.toUpperCase();
            return <Box key={group}>
              <Box display="flex" alignItems="center">
                <Checkbox
                  className={classes.checkbox}
                  size="small"
                  checked={selected === items.length}
                  indeterminate={selected > 0 && selected < items.length}
                  inputProps={{ 'aria-label': `${phaseLabel} column selection` }}
                  onChange={() => {
                    const next = new Set(visible);
                    if (selected > 0) items.forEach(column => next.delete(column.id));
                    else items.filter(column => group === 'Other' || column.field === 'approval_status' || column.field === 'work_status').forEach(column => next.add(column.id));
                    onChange(Array.from(next));
                  }}
                  disabled={saving}
                />
                <ButtonBase className={classes.phaseButton} aria-expanded={expanded} onClick={() => toggleExpanded(group)}>
                  {phaseLabel}
                  <ExpandMoreIcon fontSize="small" className={expanded ? undefined : classes.collapsedArrow} />
                </ButtonBase>
              </Box>
              <Collapse in={expanded} unmountOnExit>
                <Box pl={3} pb={0.5}>{items.map(column => <Box key={column.id}>
                  <FormControlLabel
                    className={classes.column}
                    classes={{ label: classes.columnLabel }}
                    control={<Checkbox className={classes.checkbox} size="small" checked={chosen.has(column.id)} onChange={() => toggle([column])} disabled={saving} />}
                    label={column.component ? `${column.component} Submitted` : column.label}
                  />
                </Box>)}</Box>
              </Collapse>
              <Divider />
            </Box>;
          })}
        </Box>
        <Divider />
        <Box p={1} display="flex" justifyContent="space-between">
          <Button size="small" onClick={() => onChange(visible.length === columns.length ? [] : columns.map(column => column.id))} disabled={!ready || saving}>{visible.length === columns.length ? 'Hide all' : 'Show all'}</Button>
          <Button size="small" onClick={() => onChange(saved)} disabled={!ready || !dirty || saving}>Reset</Button>
        </Box>
        <Box p={1} display="flex" justifyContent="space-between" alignItems="center">
          <Button size="small" onClick={() => setOpen(false)}>Close</Button>
          <Button size="small" variant="contained" color="primary" onClick={onSave} disabled={!ready || saving || (hasSaved && !dirty)}>{saving ? 'Saving…' : 'Save project default'}</Button>
        </Box>
        {ready && hasSaved && !dirty && !error && <Box px={2} pb={1}><Typography variant="caption" color="textSecondary">Project default is applied.</Typography></Box>}
      </Box>
    </Drawer>
  </>;
};
export default TrackerDisplaySettingsMenu;
