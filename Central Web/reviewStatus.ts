function badge(displayName: string, color: string) {
  return { displayName, style: { color, fontWeight: 600 } };
}

export type Status = ReturnType<typeof badge>;
type StatusMap = Record<string, Status>;

const commonApproval = {
  check: badge('Check', '#ca25ed'),
  clientReview: badge('Client Review', '#005fbd'),
  dirReview: badge('Dir Review', '#007fff'),
  epdReview: badge('EPD Review', '#4fa7ff'),
  clientOnHold: badge('Client On Hold', '#d69b00'),
  dirOnHold: badge('Dir On Hold', '#ffcc00'),
  epdOnHold: badge('EPD On Hold', '#ffdd55'),
  execRetake: badge('Exec Retake', '#a60000'),
  clientRetake: badge('Client Retake', '#c60000'),
  dirRetake: badge('Dir Retake', '#ff0000'),
  epdRetake: badge('EPD Retake', '#ff4f4f'),
  epdApproved: badge('EPD Approved', '#5cda82'),
  other: badge('Other', '#9a9a9a'),
  omit: badge('Omit', '#646464'),
};

export const shotApproval: StatusMap = {
  ...commonApproval,
  clientApproved: badge('Client Approved', '#45ff0d'),
  dirApproved: badge('Dir Approved', '#fff04f'),
  svApproved: badge('SV Approved', '#83e29f'),
};

export const assetApproval: StatusMap = {
  ...commonApproval,
  clientApproved: badge('Client Approved', '#1d7c39'),
  dirApproved: badge('Dir Approved', '#fae209'),
  approved: badge('Approved', '#32cd32'),
  review: badge('Review', '#ffa500'),
};

const commonWork = {
  check: badge('Check', '#e287f5'),
  cgsvOnHold: badge('CGSV On Hold', '#ffdd55'),
  svOnHold: badge('SV On Hold', '#ffe373'),
  leadOnHold: badge('Lead On Hold', '#fff04f'),
  cgsvRetake: badge('CGSV Retake', '#ff4f4f'),
  svRetake: badge('SV Retake', '#ff8080'),
  leadRetake: badge('Lead Retake', '#ffbbbb'),
  cgsvApproved: badge('CGSV Approved', '#5cda82'),
  leadApproved: badge('Lead Approved', '#b9eec9'),
  svOther: badge('SV Other', '#9a9a9a'),
  leadOther: badge('Lead Other', '#dbdbdb'),
};

export const shotWork: StatusMap = {
  ...commonWork,
  svApproved: badge('SV Approved', '#83e29f'),
};

export const assetWork: StatusMap = {
  ...commonWork,
  svApproved: badge('SV Approved', '#00ff4c'),
  review: badge('Review', '#ffa500'),
  inProgress: badge('In Progress', '#00bfff'),
  notStarted: badge('Not Started', '#d3d3d3'),
  approved: badge('Approved', '#32cd32'),
};

export function assetStatus(kind: 'work' | 'appr', value: string): Status | undefined {
  const statuses = kind === 'work' ? assetWork : assetApproval;
  const key = value.trim();
  if (Object.prototype.hasOwnProperty.call(statuses, key)) return statuses[key];
  const normalized = key.replace(/\s+/g, '').toLowerCase();
  const match = Object.keys(statuses).find(id => id.toLowerCase() === normalized);
  return match ? statuses[match] : undefined;
}
