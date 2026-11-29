# SPDX-License-Identifier: MIT
"""Synthetic format regressions; no artifact is loaded or executed."""
import ast
from pathlib import Path
import struct
import unittest

import test_native_export_diagnostics as diagnostics

VERIFY=diagnostics.VERIFY


def candidate(*, kind=15, section=1, value=0x1208, flags=0x80000400,
              protection=5, position=512, duplicates=1, cpu=0x0100000c):
    data=bytearray(1024)
    struct.pack_into('<IIIIIIII',data,0,0xfeedfacf,cpu,0,6,3,248,0,0)
    struct.pack_into('<II16sQQQQiiII',data,32,0x19,152,b'__TEXT',0x1000,768,0,768,
                     7,protection,1,0)
    struct.pack_into('<16s16sQQIIIIIIII',data,104,b'__managedcode',b'__TEXT',
                     0x1200,64,position,2,0,0,flags,0,0,0)
    struct.pack_into('<II16sQQQQiiII',data,184,0x19,72,b'__LINKEDIT',0x1300,256,768,256,1,1,0,0)
    strings=b'\0_native_answer\0'
    stroff=768+duplicates*16
    struct.pack_into('<IIIIII',data,256,2,24,768,duplicates,stroff,len(strings))
    for index in range(duplicates):
        struct.pack_into('<IBBHQ',data,768+index*16,1,kind,section,0,value)
    data[stroff:stroff+len(strings)]=strings
    return data


def parser():
    tree=ast.parse(VERIFY.read_text())
    node=next(node for node in tree.body if isinstance(node,ast.FunctionDef)
              and node.name=='executable_section_symbols')
    scope={'struct':struct}
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(VERIFY),'exec'),scope)
    return scope[node.name]


class MachOCodeExports(unittest.TestCase):
    def read(self,data=None,stdout='0000000000001208 S _native_answer\n'):
        return parser()(candidate() if data is None else data,stdout,{'native_answer'})

    def test_external_section_defined_executable_symbol_binds_exactly(self):
        self.assertEqual(self.read(),{'native_answer':dict(symbol='_native_answer',value=0x1208,
            sectionIndex=1,section='__managedcode',flags=0x80000400,segmentInitialProtection=5,nlistType=15)})

    def test_data_absolute_undefined_private_local_debug_indirect_rejected(self):
        for kind in (3,1,0x1f,14,0x2f,11):
            with self.subTest(kind=kind): self.assertEqual(self.read(candidate(kind=kind)),{})
        for flags,protection in ((0,5),(0x400,5),(0x80000400,1),(0x80000400,7),
                                 (0x80000401,5),(0x8000040c,5),(0x80000412,5)):
            with self.subTest(flags=flags,protection=protection):
                self.assertEqual(self.read(candidate(flags=flags,protection=protection)),{})

    def test_name_value_index_file_range_and_ambiguity_rejected(self):
        for data in (candidate(section=0),candidate(section=2),candidate(value=0x1240),
                     candidate(value=0x1209),candidate(position=513),candidate(duplicates=2)):
            with self.subTest(data=bytes(data[768:800])): self.assertEqual(self.read(data),{})
        self.assertEqual(self.read(stdout='00001208 S _unrelated\n'),{})
        self.assertEqual(self.read(stdout='00001208 S _native_answer\n'*2),{})

    def test_malformed_foreign_tables_commands_and_strings_fail_closed(self):
        cases=[candidate(cpu=0x01000007),candidate()[:270]]
        for offset,fmt,value in ((20,'I',4096),(36,'I',0),(260,'I',16),(264,'I',1020),
                                 (272,'I',1020),(768,'I',99),(264,'I',512),(272,'I',512),
                                 (56,'Q',(1<<64)-8),(136,'Q',(1<<64)-8),(92,'i',13)):
            data=candidate(); struct.pack_into('<'+fmt,data,offset,value); cases.append(data)
        data=candidate(); data[799]=65; cases.append(data)
        for data in cases:
            with self.subTest(header=bytes(data[:32])):
                with self.assertRaises((AssertionError,UnicodeError,struct.error)):
                    self.read(data)

    def test_actual_verifier_accepts_bound_code_s_but_not_absolute_s(self):
        case=diagnostics.NativeExportDiagnostics()
        error,_,_,record=case.execute([('Answer.dylib',6)],'00001208 S _native_answer\n',candidate=candidate())
        self.assertIsNone(error)
        self.assertEqual(record['nativePublishedPath'],'Answer.dylib')
        error,_,_,record=case.execute([('Answer.dylib',6)],'00001208 S _native_answer\n',candidate=candidate(kind=3))
        self.assertIn('expected exactly one',error)
        self.assertIsNone(record)

    def test_bound_code_s_still_requires_one_library_and_selected_architecture(self):
        case=diagnostics.NativeExportDiagnostics()
        error,_,rows,record=case.execute([('first.dylib',6),('second.dylib',6)],
            '00001208 S _native_answer\n',candidate=candidate())
        self.assertIn('expected exactly one',error)
        self.assertEqual(rows[0]['matchingLibraries'],2)
        self.assertIsNone(record)
        error,_,_,record=case.execute([('Answer.dylib',6)],'00001208 S _native_answer\n',
                                    candidate=candidate(cpu=0x01000007))
        self.assertIn('target does not match',error)
        self.assertIsNone(record)

    def test_malformed_s_metadata_retains_bytes_and_fails_even_with_t(self):
        malformed=candidate()
        struct.pack_into('<I',malformed,20,4096)
        case=diagnostics.NativeExportDiagnostics()
        error,_,rows,record=case.execute([('Answer.dylib',6)],
            '00001208 S _native_answer\n00001208 T _native_answer\n',candidate=malformed)
        self.assertIn('invalid Mach-O executable-symbol metadata',error)
        self.assertEqual(rows[0]['candidates'][0]['symbolMetadataError'],'AssertionError')
        self.assertIn('NATIVE_EXPORT_BYTES_MANIFEST',case.last_output)
        self.assertIn('NATIVE_EXPORT_BYTES_CHUNK',case.last_output)
        self.assertIsNone(record)


if __name__=='__main__': unittest.main()
