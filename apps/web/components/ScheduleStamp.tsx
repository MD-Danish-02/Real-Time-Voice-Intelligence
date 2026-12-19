export function ScheduleStamp({ at, timeZone }: { at: string | null; timeZone?: string }) {
  const date=at ? new Date(at) : null;
  if(!date || !Number.isFinite(date.getTime()))return <span className="schedule-stamp"><small>Date</small><strong>—</strong></span>;
  let month:string,day:string;
  try { month=date.toLocaleDateString('en',{month:'short',timeZone});day=date.toLocaleDateString('en',{day:'2-digit',timeZone}); }
  catch { month=date.toLocaleDateString('en',{month:'short'});day=date.toLocaleDateString('en',{day:'2-digit'}); }
  return <span className="schedule-stamp" aria-hidden="true"><small>{month}</small><strong>{day}</strong></span>;
}
