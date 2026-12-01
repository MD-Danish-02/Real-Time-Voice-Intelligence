const fs=require('fs');
const p='apps/web/app/page.tsx';let s=fs.readFileSync(p,'utf8');
s=s.replace('AcousticMark, AcousticRibbon, JadeSculpture, ProviderLogo, Wordmark','AcousticMark, AcousticRibbon, JadeSculpture, ProviderLogo, Wordmark, useDialogFocus, SummaryBars');
s=s.replace(/(function (?:ConnectModal|GoogleSheetsConfigModal|LeadDetailModal|ExcelImportModal)\([^\n]+\{\r?\n)/g,'$1  const dialogRef = useDialogFocus(onClose);\n');
s=s.replace(/<div className="modal( modal-wide)?" role="dialog"/g,'<div ref={dialogRef} className="modal$1" role="dialog"');
const start=s.indexOf('<div className="dashboard-call-stats">');const end=s.indexOf(' : <EmptyState',start);
if(start>=0&&end>start)s=s.slice(0,start)+'<SummaryBars items={[{label:"Inbound",value:analytics.calls.inbound},{label:"Outbound",value:analytics.calls.outbound},{label:"Answered",value:analytics.calls.answered,gold:true},{label:"Failed",value:analytics.calls.failed}]} />'+s.slice(end);
fs.writeFileSync(p,s);
const colors={hubspot:'FF7A59',salesforce:'00A1E0',zoho:'E42527',googlesheets:'34A853',microsoftexcel:'217346'};for(const [name,color]of Object.entries(colors)){const f='apps/web/public/brands/'+name+'.svg';if(fs.existsSync(f)){let t=fs.readFileSync(f,'utf8'); if(!t.includes('<svg fill='))fs.writeFileSync(f,t.replace('<svg ','<svg fill="#'+color+'" '));}}
