const fs=require('fs');
const postcss=require('postcss');
const root=postcss.parse(fs.readFileSync('app/porcelain.css','utf8')+'\n'+fs.readFileSync('app/refinement.css','utf8'));
// Merge exact selectors within each cascade scope, preserving their final position.
function consolidate(parent){
 const rules=new Map();
 for(const node of [...parent.nodes]){
  if(node.type==='atrule'&&node.nodes)consolidate(node);
  if(node.type!=='rule')continue;
  const previous=rules.get(node.selector);
  if(previous){node.prepend(...previous.nodes.map(n=>n.clone()));previous.remove();}
  const seen=new Set();
  for(const decl of [...node.nodes].reverse())if(decl.type==='decl'){const key=decl.prop+':'+decl.important;if(seen.has(key))decl.remove();else seen.add(key);}
  rules.set(node.selector,node);
 }
}
consolidate(root);
fs.writeFileSync('app/porcelain.css',root.toString());
const global=postcss.parse(fs.readFileSync('app/globals.css','utf8'));
const tokens=new Set();root.nodes.filter(n=>n.type==='rule'&&n.selector===':root').forEach(n=>n.walkDecls(d=>tokens.add(d.prop)));
global.nodes.filter(n=>n.type==='rule'&&n.selector===':root').forEach(n=>n.walkDecls(d=>{if(tokens.has(d.prop))d.remove();}));
fs.writeFileSync('app/globals.css',global.toString().replaceAll('.metric-icon.indigo','.metric-icon.jade'));
const manifest={sources:{simpleIcons:'https://github.com/simple-icons/simple-icons/tree/11.15.0/icons',pipedrive:'https://github.com/gilbarbara/logos/blob/main/logos/pipedrive.svg',plivo:'https://www.plivo.com/images/plivo-logo.svg',inter:'https://github.com/google/fonts/tree/main/ofl/inter'},license:'Simple Icons and gilbarbara/logos: CC0-1.0. Brand trademarks remain with their respective owners; used for provider identification. Plivo: official brand asset, trademark retained. Inter: SIL OFL 1.1.',assets:fs.readdirSync('public/brands').filter(n=>n.endsWith('.svg')).map(file=>({file,bytes:fs.statSync('public/brands/'+file).size}))};
fs.writeFileSync('public/brands/sources.json',JSON.stringify(manifest,null,2)+'\n');
