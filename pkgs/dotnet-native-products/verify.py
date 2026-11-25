# SPDX-License-Identifier: MIT
"""Bind owned managed PE export metadata to an actual native shared library."""
import base64
import hashlib
import json
import re
from pathlib import Path
import shutil
import struct
import subprocess
import sys

def retain_failed_candidates(candidates):
    """Failure-only data receipt; never executes bytes or changes export acceptance.

    Failed Nix outputs may be removed. Full build logs retain this bounded
    transport independently of output realization. Decode only as inert data.
    """
    remaining=4*1024*1024
    for relative,data in candidates[:2]:
        if len(data)>2*1024*1024 or len(data)>remaining:
            print('NATIVE_EXPORT_BYTES_SKIPPED '+json.dumps({'path':relative,
                'size':len(data),'reason':'candidate byte bound'}),flush=True)
            continue
        remaining-=len(data)
        digest=hashlib.sha256(data).hexdigest()
        chunks=(len(data)+32767)//32768
        print('NATIVE_EXPORT_BYTES_MANIFEST '+json.dumps({'path':relative,
            'size':len(data),'sha256':digest,'chunks':chunks,'encoding':'base64',
            'nativeSuccessClaimed':False},separators=(',',':')),flush=True)
        for index in range(chunks):
            print('NATIVE_EXPORT_BYTES_CHUNK '+json.dumps({'sha256':digest,'index':index,
                'data':base64.b64encode(data[index*32768:(index+1)*32768]).decode('ascii')},
                separators=(',',':')),flush=True)

def nm_provider():
    provider={'selected':shutil.which('nm')}
    if provider['selected']:
        try:
            resolved=Path(provider['selected']).resolve(strict=True)
            provider['resolved']=str(resolved)
            if resolved.stat().st_size<=64*1024*1024:
                digest=hashlib.sha256()
                with resolved.open('rb') as file:
                    for block in iter(lambda:file.read(65536),b''): digest.update(block)
                provider['sha256']=digest.hexdigest()
            else: provider['hashNotComputed']='provider exceeds 64 MiB diagnostic bound'
        except OSError as error: provider['inspectionError']=str(error)[:1024]
    return provider

def executable_section_symbols(data, stdout, requested):
    """Bind nm's ambiguous S classification to external, file-backed code nlists."""
    rows={}
    for line in stdout.splitlines():
        fields=line.split()
        if len(fields)==3 and fields[1]=='S' and fields[2].removeprefix('_') in requested:
            try: value=int(fields[0],16)
            except ValueError: continue
            rows.setdefault(fields[2],[]).append(value)
    if not rows: return {}
    def require(condition):
        assert condition, 'invalid Mach-O executable-symbol metadata'
    require(len(data)>=32)
    require(data[:4]==b'\xcf\xfa\xed\xfe' and struct.unpack_from('<I',data,4)[0]==0x0100000c
            and struct.unpack_from('<I',data,12)[0]==6)
    count,size=struct.unpack_from('<II',data,16)
    end=32+size
    require(end<=len(data) and count<=size//8)
    offset=32; sections=[]; table=None
    for _ in range(count):
        require(offset+8<=end)
        command,length=struct.unpack_from('<II',data,offset)
        require(length>=8 and length%8==0 and offset+length<=end)
        if command==0x19:
            require(length>=72)
            segment,vm,vmsize,fileoff,filesize,maxprot,prot,nsections,_=struct.unpack_from('<16sQQQQiiII',data,offset+8)
            require(72+nsections*80==length and fileoff+filesize<=len(data))
            require(vm+vmsize<=1<<64 and 0<=prot<=7 and 0<=maxprot<=7 and prot&~maxprot==0)
            for index in range(nsections):
                row=offset+72+index*80
                name,owner,address,nbytes,position=struct.unpack_from('<16s16sQQI',data,row)
                flags=struct.unpack_from('<I',data,row+64)[0]
                require(address+nbytes<=1<<64)
                sections.append((name,owner,address,nbytes,position,flags,segment,vm,vmsize,fileoff,filesize,prot))
        elif command==2:
            require(length==24 and table is None)
            table=struct.unpack_from('<IIII',data,offset+8)
        offset+=length
    require(offset==end)
    if table is None: return {}
    symoff,nsyms,stroff,strsize=table
    require(symoff>=end and symoff+nsyms*16<=len(data) and stroff>=end and stroff+strsize<=len(data))
    require(symoff+nsyms*16<=stroff or stroff+strsize<=symoff)
    for section in sections:
        position,nbytes,flags=section[4],section[3],section[5]
        if flags&0xff not in (1,12,18) and nbytes:
            require(position+nbytes<=symoff or symoff+nsyms*16<=position)
            require(position+nbytes<=stroff or stroff+strsize<=position)
    strings=data[stroff:stroff+strsize]; definitions={}
    for index in range(nsyms):
        string,kind,section,description,value=struct.unpack_from('<IBBHQ',data,symoff+index*16)
        require(string<len(strings))
        stop=strings.find(b'\0',string)
        require(stop!=-1)
        name=strings[string:stop].decode('utf-8')
        if name in rows and not kind&0xe0 and kind&1:
            definitions.setdefault(name,[]).append((kind,section,value))
    accepted={}
    for name,values in rows.items():
        entries=definitions.get(name,[])
        if len(values)!=1 or len(entries)!=1: continue
        kind,index,value=entries[0]
        if kind&0x10 or kind&0x0e!=0x0e or value!=values[0] or not 1<=index<=len(sections): continue
        section,owner,address,nbytes,position,flags,segment,vm,vmsize,fileoff,filesize,prot=sections[index-1]
        if not (prot&4 and prot&1 and not prot&2 and flags&0x80000000): continue
        if flags&0xff in (1,12,18): continue
        if not (owner==segment and vm<=address and address+nbytes<=vm+vmsize
                and address<=value<address+nbytes and position>=end
                and fileoff<=position and position+nbytes<=fileoff+filesize
                and position+nbytes<=len(data) and position-fileoff==address-vm): continue
        accepted[name.removeprefix('_')]={'symbol':name,'value':value,'sectionIndex':index,
            'section':section.split(b'\0')[0].decode('ascii',errors='replace'),
            'flags':flags,'segmentInitialProtection':prot,'nlistType':kind}
    return accepted

def section_diagnostics(data):
    """Observe Mach-O sections; malformed/large metadata never becomes acceptance."""
    try:
        count,size=struct.unpack_from('<II',data,16)
        if count>256 or size>1024*1024 or 32+size>len(data):
            return {'inspectionError':'load-command diagnostic bound'}
        offset=32; sections=[]
        for _ in range(count):
            command,length=struct.unpack_from('<II',data,offset)
            if length<8 or offset+length>32+size:
                return {'inspectionError':'invalid load-command bounds'}
            if command==0x19:
                if length<72: return {'inspectionError':'short segment command'}
                nsections=struct.unpack_from('<I',data,offset+64)[0]
                if 72+nsections*80>length or len(sections)+nsections>256:
                    return {'inspectionError':'section diagnostic bound'}
                protection=struct.unpack_from('<I',data,offset+60)[0]
                for index in range(nsections):
                    row=offset+72+index*80
                    name,segment,address,size_bytes=struct.unpack_from('<16s16sQQ',data,row)
                    flags=struct.unpack_from('<I',data,row+64)[0]
                    sections.append({'name':name.split(b'\0')[0].decode('ascii',errors='replace'),
                        'segment':segment.split(b'\0')[0].decode('ascii',errors='replace'),
                        'address':address,'size':size_bytes,'flags':flags,'segmentInitialProtection':protection})
            offset+=length
        return {'sections':sections}
    except struct.error:
        return {'inspectionError':'truncated section metadata'}

spec=json.loads(Path(sys.argv[1]).read_text())
published=Path(sys.argv[2]).resolve(strict=True)
metadata=json.loads(Path(sys.argv[3]).read_text())
out=Path(sys.argv[4])
assert metadata['assembly']==spec['assembly'], 'managed assembly does not belong to selected project'
owned={e['entryPoint']:e for e in metadata['exports']}
for name in spec['exports']:
    assert name in owned, 'export absent from owned PE metadata: '+name
    conventions=[c.split(',')[0].strip() for c in owned[name]['callingConventions']]
    assert not conventions or conventions==['System.Runtime.CompilerServices.CallConvCdecl'], 'export is not a platform C ABI: '+name

matches=[]
invalid_symbol_metadata=False
diagnostics=[]
failed_candidates=[]
diagnostic_files=0
for path in published.rglob('*'):
    if not path.is_file(): continue
    assert path.resolve().is_relative_to(published), 'native publish symlink escapes output'
    data=path.read_bytes()
    magic=data[:32]
    diagnostic_files+=1
    diagnostic={'path':str(path.relative_to(published)), 'magic':magic[:8].hex(),
                'size':path.stat().st_size}
    if len(diagnostics)<64: diagnostics.append(diagnostic)
    if magic[:4]==b'\x7fELF':
        assert magic[4:6]==b'\x02\x01', 'expected 64-bit little-endian native library'
        kind,machine=struct.unpack_from('<HH',magic,16)
        diagnostic.update(format='ELF',kind=kind,machine=machine)
        if kind!=3: continue
        expected={'x86_64-linux':62,'aarch64-linux':183}.get(spec['system'])
        assert machine==expected, 'native ELF target does not match selected system'
        result=subprocess.run(['nm','-D','--defined-only','--format=posix',str(path)],check=True,capture_output=True,text=True)
        symbols={line.split()[0].split('@')[0] for line in result.stdout.splitlines() if len(line.split())>=2 and line.split()[1] in ('T','W')}
    elif magic[:4]==b'\xcf\xfa\xed\xfe':
        cpu,subtype,kind=struct.unpack_from('<III',magic,4)
        diagnostic.update(format='Mach-O',kind=kind,cpu=cpu)
        diagnostic.update(section_diagnostics(data))
        if kind!=6: continue
        assert spec['system']=='aarch64-darwin' and cpu==0x0100000c, 'native Mach-O target does not match selected system'
        result=subprocess.run(['nm','-gU',str(path)],check=True,capture_output=True,text=True)
        symbols={line.split()[-1].removeprefix('_') for line in result.stdout.splitlines() if len(line.split())>=3 and line.split()[-2] in ('T','W')}
        # Retain only declared-export-bearing produced arm64 dylibs on failure.
        observed={line.split()[-1].removeprefix('_') for line in result.stdout.splitlines()
                  if len(line.split())==3 and line.split()[-2] in ('T','W','S')}
        if (path.name==spec['assembly']+'.dylib' and not path.is_symlink()
                and set(spec['exports']) & observed and len(failed_candidates)<2):
            if len(data)<=2*1024*1024 and sum(len(value) for _,value in failed_candidates)+len(data)<=4*1024*1024:
                failed_candidates.append((str(path.relative_to(published)),data))
            else:
                diagnostic['candidateBytesSkipped']='candidate byte bound'

        try:
            bindings=executable_section_symbols(data,result.stdout,set(spec['exports']))
        except (AssertionError, UnicodeError, struct.error) as error:
            invalid_symbol_metadata=True
            diagnostic['symbolMetadataError']=type(error).__name__
            bindings={}
        symbols.update(bindings)
        if bindings:
            print('NATIVE_EXPORT_SECTION_BINDINGS '+json.dumps({'path':str(path.relative_to(published)),
                'librarySHA256':hashlib.sha256(data).hexdigest(),'nmProvider':nm_provider(),
                'nmArgv':result.args,'nmExitCode':result.returncode,
                'bindings':bindings},sort_keys=True,separators=(',',':')),flush=True)
    else: continue
    diagnostic.update(nmArgv=result.args, nmExitCode=result.returncode,
        nmStdout=result.stdout[:32768], nmStderr=result.stderr[:4096],
        nmStdoutTruncated=len(result.stdout)>32768, nmStderrTruncated=len(result.stderr)>4096,
        definedSymbolCount=len(symbols), selectedExportsFound=sorted(set(spec['exports']) & symbols),
        selectedExportsMissing=sorted(set(spec['exports']) - symbols))
    if set(spec['exports'])<=symbols: matches.append((path,symbols))
if len(matches)!=1 or invalid_symbol_metadata:
    retention_error=None
    try:
        retain_failed_candidates(failed_candidates)
    except Exception as error:
        # Retention must never turn a failed cardinality check into success.
        # Do not let a best-effort transport error replace that original gate.
        retention_error=type(error).__name__
    # Report observations without changing candidate, architecture or export gates.
    provider=nm_provider()
    print('NATIVE_EXPORT_DIAGNOSTIC '+json.dumps({'system':spec['system'],
        'expectedExports':spec['exports'], 'matchingLibraries':len(matches),
        'filesSeen':diagnostic_files, 'filesRetained':len(diagnostics),
        'filesOmitted':diagnostic_files-len(diagnostics),
        'nmProvider':provider, 'candidates':diagnostics,
        'candidateByteRetentionError':retention_error},separators=(',',':')),flush=True)
assert not invalid_symbol_metadata, 'invalid Mach-O executable-symbol metadata'
assert len(matches)==1, 'expected exactly one native library defining all selected owned exports'
selected,symbols=matches[0]
(out/'lib').mkdir(parents=True,exist_ok=True)
proof=out/'native-proof';proof.mkdir()
shutil.copytree(published,proof/'published')
shutil.copyfile(selected,out/spec['library'])
shutil.copyfile(sys.argv[3],proof/'managed-exports.json')
assembly=Path(sys.argv[5]).resolve(strict=True)
assert assembly.is_relative_to(Path.cwd().resolve()), 'managed input is outside selected project source'
assert hashlib.sha256(assembly.read_bytes()).hexdigest()==metadata['sha256'], 'managed PE differs from inspected compiler input'
shutil.copyfile(assembly,proof/'managed-input.dll')
responses=sorted(Path.cwd().rglob('*.ilc.rsp'))
assert responses, 'native compiler response graph missing'
for response in responses:
    target=proof/'compiler-responses'/response.relative_to(Path.cwd())
    target.parent.mkdir(parents=True,exist_ok=True)
    shutil.copyfile(response,target)
record={'assembly':metadata['assembly'],'managedSha256':metadata['sha256'],'library':spec['library'],
        'nativePublishedPath':str(selected.relative_to(published)),
        'nativeSha256':hashlib.sha256(selected.read_bytes()).hexdigest(),
        'exports':{n:owned[n] for n in spec['exports']},'system':spec['system'],
        'runtime':{'initialization':'native-loader','lifetime':'process','unload':False}}
# Fixed-width CLI scalar and unmanaged pointer signatures can be represented
# directly in a C declaration. Aggregate layouts remain explicit metadata.
primitive={'Void':'void','SByte':'int8_t','Byte':'uint8_t','Int16':'int16_t','UInt16':'uint16_t',
           'Int32':'int32_t','UInt32':'uint32_t','Int64':'int64_t','UInt64':'uint64_t',
           'IntPtr':'intptr_t','UIntPtr':'uintptr_t','Single':'float','Double':'double'}
def ctype(value):
    if value in primitive:return primitive[value]
    if value.endswith('*'):
        base=ctype(value[:-1]);return None if base is None else base+'*'
    return None
include=out/'include';include.mkdir()
declarations=[];unsupported=[]
for entry in spec['exports']:
    method=owned[entry];result=ctype(method['returnType']);parameters=[ctype(p) for p in method['parameters']]
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',entry) or result is None or any(p is None for p in parameters):
        unsupported.append(entry);continue
    declarations.append(result+' '+entry+'('+(', '.join(p+' arg'+str(i) for i,p in enumerate(parameters)) or 'void')+');')
record['header']=None
if not unsupported:
    body='\n'.join(declarations)+'\n'
    guard='PURIFIER_NATIVE_'+metadata['sha256'][:24].upper()
    header='#ifndef '+guard+'\n#define '+guard+'\n#include <stdint.h>\n#ifdef __cplusplus\nextern "C" {\n#endif\n'+body+'#ifdef __cplusplus\n}\n#endif\n#endif\n'
    (include/(spec['name']+'.h')).write_text(header)
    (include/(spec['name']+'.cdef')).write_text(body)
    record['header']='include/'+spec['name']+'.h'
record['headerUnsupportedExports']=unsupported
pc=out/'lib/pkgconfig';pc.mkdir()
(pc/(spec['name']+'.pc')).write_text('prefix='+str(out)+'\nlibdir=${prefix}/lib\nincludedir=${prefix}/include\n\nName: '+spec['name']+'\nDescription: NativeAOT '+metadata['assembly']+'\nVersion: '+metadata['assemblyVersion']+'\nLibs: -L${libdir} -l'+spec['name']+'\nCflags: -I${includedir}\n')
(out/'native-products.json').write_text(json.dumps(record,indent=2,sort_keys=True)+'\n')
