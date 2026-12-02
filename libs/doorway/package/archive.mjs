// Writes a Debian archive byte for byte: an `ar` archive of two gzipped tars.
//
// Nothing here calls dpkg-deb, which exists only on Debian, and every member
// carries one fixed time and owner, so the same files give the same bytes
// wherever the package is built.
import { gzipSync } from 'node:zlib';

// A fixed time for every member of the archive.
const ARCHIVE_MTIME_SECONDS = 1_704_067_200;
const TAR_BLOCK_SIZE = 512;
const TAR_NAME_LENGTH = 100;
const TAR_PREFIX_LENGTH = 155;
// The member GNU tar writes ahead of a file whose path fits no header, which dpkg reads.
const GNU_LONG_NAME_MEMBER = '././@LongLink';
const ELF_MAGIC = Buffer.from([0x7f, 0x45, 0x4c, 0x46]);

const EXECUTABLE_MODE = 0o755;
const PLAIN_MODE = 0o644;

/** Whether a file's bytes are those of an ELF program or library. */
export function isElf(content) {
  return content.subarray(0, ELF_MAGIC.length).equals(ELF_MAGIC);
}

/** A script and a compiled program are executable; everything else is not. */
function modeOf(content) {
  const isScript = content.subarray(0, 2).toString('latin1') === '#!';
  return isScript || isElf(content) ? EXECUTABLE_MODE : PLAIN_MODE;
}

function octal(value, width) {
  return value.toString(8).padStart(width - 1, '0') + '\0';
}

/** Split a path over the header's two name fields, at a slash, or null when it fits neither way. */
function splitTarName(path) {
  if (Buffer.byteLength(path) <= TAR_NAME_LENGTH) {
    return { name: path, prefix: '' };
  }
  for (let index = path.indexOf('/'); index !== -1; index = path.indexOf('/', index + 1)) {
    const prefix = path.slice(0, index);
    const name = path.slice(index + 1);
    if (Buffer.byteLength(prefix) <= TAR_PREFIX_LENGTH && Buffer.byteLength(name) <= TAR_NAME_LENGTH && name !== '') {
      return { name, prefix };
    }
  }
  return null;
}

function tarHeader(name, prefix, mode, size, typeFlag) {
  const header = Buffer.alloc(TAR_BLOCK_SIZE);
  header.write(name, 0, TAR_NAME_LENGTH, 'utf-8');
  header.write(octal(mode, 8), 100, 8, 'ascii');
  header.write(octal(0, 8), 108, 8, 'ascii');
  header.write(octal(0, 8), 116, 8, 'ascii');
  header.write(octal(size, 12), 124, 12, 'ascii');
  header.write(octal(ARCHIVE_MTIME_SECONDS, 12), 136, 12, 'ascii');
  header.write('        ', 148, 8, 'ascii');
  header.write(typeFlag, 156, 1, 'ascii');
  header.write('ustar\0', 257, 6, 'ascii');
  header.write('00', 263, 2, 'ascii');
  header.write('root', 265, 32, 'ascii');
  header.write('root', 297, 32, 'ascii');
  header.write(prefix, 345, TAR_PREFIX_LENGTH, 'utf-8');
  let checksum = 0;
  for (const byte of header) {
    checksum += byte;
  }
  header.write(checksum.toString(8).padStart(6, '0') + '\0 ', 148, 8, 'ascii');
  return header;
}

function paddingAfter(size) {
  return Buffer.alloc((TAR_BLOCK_SIZE - (size % TAR_BLOCK_SIZE)) % TAR_BLOCK_SIZE);
}

/** The blocks of one member: its header, preceded by its whole path when the header cannot hold it. */
function tarMemberHeader(path, mode, size, typeFlag) {
  const split = splitTarName(path);
  if (split !== null) {
    return [tarHeader(split.name, split.prefix, mode, size, typeFlag)];
  }
  const longName = Buffer.from(`${path}\0`, 'utf-8');
  // What a reader that does not know the long-name member sees: the path cut short at a whole character.
  const shortName = Buffer.from(path, 'utf-8').subarray(0, TAR_NAME_LENGTH).toString('utf-8').replace(/�$/, '');
  return [
    tarHeader(GNU_LONG_NAME_MEMBER, '', PLAIN_MODE, longName.length, 'L'),
    longName,
    paddingAfter(longName.length),
    tarHeader(shortName, '', mode, size, typeFlag),
  ];
}

/** A gzipped tar of files (a map of path to bytes), with an entry for every directory above them. */
export function tarGz(contentByPath) {
  const directories = new Set(['./']);
  for (const path of contentByPath.keys()) {
    const segments = path.split('/');
    for (let count = 1; count < segments.length; count += 1) {
      directories.add(`./${segments.slice(0, count).join('/')}/`);
    }
  }
  const blocks = [];
  for (const directory of [...directories].sort()) {
    blocks.push(...tarMemberHeader(directory, EXECUTABLE_MODE, 0, '5'));
  }
  for (const path of [...contentByPath.keys()].sort()) {
    const content = contentByPath.get(path);
    blocks.push(...tarMemberHeader(`./${path}`, modeOf(content), content.length, '0'));
    blocks.push(content);
    blocks.push(paddingAfter(content.length));
  }
  blocks.push(Buffer.alloc(2 * TAR_BLOCK_SIZE));
  return gzipSync(Buffer.concat(blocks), { level: 9 });
}

function arMember(name, content) {
  const header = Buffer.from(
    name.padEnd(16) +
      String(ARCHIVE_MTIME_SECONDS).padEnd(12) +
      '0'.padEnd(6) +
      '0'.padEnd(6) +
      '100644'.padEnd(8) +
      String(content.length).padEnd(10) +
      '`\n',
    'ascii'
  );
  return Buffer.concat([header, content, Buffer.alloc(content.length % 2, '\n')]);
}

/** The Debian archive of a package's control files and its data files, each a map of path to bytes. */
export function debArchive(controlFiles, dataFiles) {
  return Buffer.concat([
    Buffer.from('!<arch>\n', 'ascii'),
    arMember('debian-binary', Buffer.from('2.0\n', 'ascii')),
    arMember('control.tar.gz', tarGz(controlFiles)),
    arMember('data.tar.gz', tarGz(dataFiles)),
  ]);
}
