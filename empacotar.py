from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
import json
from xml.etree import ElementTree as ET

root = Path(__file__).parent
src = root / 'extensao'
backend = root / 'backend'
meta = json.loads((src / 'package.json').read_text(encoding='utf8'))
manifest = f"""<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">
<Metadata><Identity Language="en-US" Id="{meta['name']}" Version="{meta['version']}" Publisher="{meta['publisher']}"/>
<DisplayName>{meta['displayName']}</DisplayName><Description xml:space="preserve">{meta['description']}</Description>
<Tags>writing,citations,research</Tags><Categories>Other</Categories><Properties>
<Property Id="Microsoft.VisualStudio.Code.Engine" Value="{meta['engines']['vscode']}"/>
<Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="workspace"/>
</Properties></Metadata>
<Installation><InstallationTarget Id="Microsoft.VisualStudio.Code"/></Installation><Dependencies/>
<Assets><Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/></Assets></PackageManifest>"""
types = (
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="json" ContentType="application/json"/>'
    '<Default Extension="js" ContentType="application/javascript"/>'
    '<Default Extension="py" ContentType="text/x-python"/>'
    '<Default Extension="sql" ContentType="text/plain"/>'
    '<Default Extension="html" ContentType="text/html"/>'
    '<Default Extension="vsixmanifest" ContentType="text/xml"/>'
    '</Types>'
)
out = root / f"{meta['name']}.vsix"
ext_files = ('package.json', 'extension.js', 'core.js', 'apiClient.js', 'sync.js', 'localServer.js', 'linter.js', 'citations.js')
backend_files = (
    '001.sql', '002.sql', '003.sql', 'config.py', 'library.py', 'catalog.py', 'pages.py', 'pdf_extract_child.py',
    'semantic.py', 'hybrid.py', 'reranker.py', 'structured.py', 'worker.py',
    'service.py', 'auth.py', 'api.py', 'server.py', 'view.py', 'web.html',
)
with ZipFile(out, 'w', ZIP_DEFLATED) as z:
    for name, xml in [('extension.vsixmanifest', manifest), ('[Content_Types].xml', types)]:
        ET.fromstring(xml)
        z.writestr(name, xml)
    for name in ext_files:
        z.write(src / name, 'extension/' + name)
    for name in backend_files:
        z.write(backend / name, 'extension/backend/' + name)
with ZipFile(out) as z:
    assert z.testzip() is None
    print(out.name, len(z.namelist()), 'arquivos', out.stat().st_size, 'bytes')
