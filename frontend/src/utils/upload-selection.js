// Keep this list in sync with ALLOWED_SUFFIXES in backend/app/main.py.
const supportedSuffixes = new Set([
  '.pdf', '.xlsx', '.xls', '.docx', '.doc', '.csv', '.txt',
  '.md', '.markdown', '.html', '.json', '.xml',
  '.pptx', '.ppt', '.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff', '.webp',
  '.zip', '.rar', '.7z', '.tar', '.gz', '.tgz',
]);
const archiveSuffixes = new Set(['.zip', '.rar', '.7z', '.tar', '.gz', '.tgz']);

export const UPLOAD_ACCEPT = [...supportedSuffixes].join(',');

function fileSuffix(file) {
  const name = String(file?.name || '');
  const dot = name.lastIndexOf('.');
  return dot > 0 && !/^\.+$/.test(name.slice(0, dot)) ? name.slice(dot).toLowerCase() : '';
}

export function isArchiveUpload(file) {
  return archiveSuffixes.has(fileSuffix(file));
}

export function uploadFileKey(file) {
  return JSON.stringify([file.name, file.size, file.lastModified || 0]);
}

export function validateUploadSelection(selection, queue = []) {
  const seen = new Set(queue.map(uploadFileKey));
  const accepted = [];
  const issues = [];
  for (const file of Array.from(selection || [])) {
    const key = uploadFileKey(file);
    const reason = !supportedSuffixes.has(fileSuffix(file))
      ? 'unsupported'
      : file.size <= 0
        ? 'empty'
        : seen.has(key)
          ? 'duplicate'
          : '';
    if (reason) {
      issues.push({ name: file.name, reason });
    } else {
      accepted.push(file);
      seen.add(key);
    }
  }
  return { accepted, issues };
}
