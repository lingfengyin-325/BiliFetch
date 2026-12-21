// 保存确认匹配（纯函数，可在 Node 中测试）
export function baseName(p) {
  return String(p || "").split(/[\\/]/).pop();
}

// 回退比较的完整文件名：保留扩展名，仅去掉 Chrome 冲突时加的后缀 “ (n)”
export function normFullName(n) {
  return baseName(n).replace(/ \(\d+\)(\.[^.]*)?$/, "$1");
}

// 判断一条下载记录是否属于本次保存：优先按 Blob URL 精确匹配；
// 回退必须完整文件名（含扩展名）一致，避免同主干不同扩展名（foo.zip / foo.mp4）被误认。
export function downloadMatches(item, pending) {
  if (!item || !pending) return false;
  const urlOk = !!(pending.url && item.url && String(item.url) === String(pending.url));
  const name = baseName(item.filename);
  const want = baseName(pending.name);
  const nameOk = !!name && !!want && normFullName(name) === normFullName(want);
  return urlOk || nameOk;
}
