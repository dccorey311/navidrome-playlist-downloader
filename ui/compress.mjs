// The server sends a .br or .gz file in place of the plain one to browsers that accept it,
// but doesn't compress anything itself.
import { readFileSync, readdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { brotliCompressSync, gzipSync } from 'node:zlib';

const root = join(import.meta.dirname, 'dist/metube/browser');
for (const name of readdirSync(root, { recursive: true })) {
  if (/\.(js|css|html|svg|json|webmanifest)$/.test(name)) {
    const path = join(root, name);
    const content = readFileSync(path);
    writeFileSync(`${path}.br`, brotliCompressSync(content));
    writeFileSync(`${path}.gz`, gzipSync(content, { level: 9 }));
  }
}
