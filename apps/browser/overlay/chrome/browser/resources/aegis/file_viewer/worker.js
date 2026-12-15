// Copyright 2026 GCSA
// iOS 的文件源可由宿主从应用包预装相同的静态脚本。
const scriptPaths = ['parser.js', 'vendor/mammoth.min.js', 'vendor/xlsx.full.min.js', 'vendor/markdown-it.min.js'];
const invalidComponent = new Error('Invalid reader component');
const workerScripts = self.trustedTypes?.createPolicy('aegis-file-scripts', {
  createScriptURL(path) {
    if (!scriptPaths.includes(path)) throw invalidComponent;
    return path;
  },
});
const loadScript = path => importScripts(workerScripts ? workerScripts.createScriptURL(path) : path);
self.onmessage = async ({data}) => {
  try {
    if (!self.AegisFileParser) loadScript('parser.js');
    const ext = data.name.toLowerCase().split('.').pop();
    if (ext === 'docx' && !self.mammoth) loadScript('vendor/mammoth.min.js');
    if (['xlsx', 'xls'].includes(ext) && !self.XLSX) loadScript('vendor/xlsx.full.min.js');
    if (['md', 'markdown'].includes(ext) && !self.markdownit) loadScript('vendor/markdown-it.min.js');
    const result = await self.AegisFileParser.parse(data.name, data.bytes, data.encoding, data.unsupportedImage);
    const transfer = result.markupBytes ? [result.markupBytes.buffer] : [];
    self.postMessage({result}, transfer);
  } catch (error) {
    const code = error === invalidComponent ? 'component' : self.AegisFileParser?.errorCode(error);
    const fallback = /password|encrypt/i.test(String(error?.message || '')) ? 'encrypted' : 'unknown';
    self.postMessage({error: code || fallback});
  }
};
