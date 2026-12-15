"""mega_public: decrypting a public folder listing locally. The folder is built here with the same AES scheme MEGA uses."""
import base64
import json
import os
import struct
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

import mega_public as mp  # noqa: E402
from Cryptodome.Cipher import AES  # noqa: E402


def b64e(b: bytes) -> str:
    return base64.b64encode(b).decode().replace('+', '-').replace('/', '_').rstrip('=')


FOLDER_KEY = bytes(range(16))


def pad(b: bytes) -> bytes:
    return b + b'\0' * (-len(b) % 16)


def node(handle, parent, name, is_file, size=0, foreign_first=False):
    """A node as MEGA's API returns it: attributes under the node key, the node key wrapped under the folder key."""
    if is_file:
        k32 = os.urandom(32)
        w = struct.unpack('>8I', k32)
        key16 = struct.pack('>4I', w[0] ^ w[4], w[1] ^ w[5], w[2] ^ w[6], w[3] ^ w[7])
        raw = k32
    else:
        key16 = raw = os.urandom(16)
    attr = AES.new(key16, AES.MODE_CBC, b'\0' * 16).encrypt(pad(b'MEGA' + json.dumps({'n': name}).encode()))
    wrapped = AES.new(FOLDER_KEY, AES.MODE_ECB).encrypt(raw)
    k = f'{handle}:{b64e(wrapped)}'
    if foreign_first:       # a key addressed to someone else comes first; it does not open with the folder key
        k = f'USER1234:{b64e(os.urandom(len(raw)))}/' + k
    return {'h': handle, 'p': parent, 't': 0 if is_file else 1, 's': size if is_file else None, 'ts': 1, 'a': b64e(attr),
            'k': k}


class MegaPublicTests(unittest.TestCase):
    def test_link_parsing(self):
        self.assertEqual(mp.parse_link('https://mega.nz/folder/9ApByA5b#JvZtYJz'), ('9ApByA5b', 'JvZtYJz'))
        self.assertEqual(mp.file_link('https://mega.nz/folder/H#K', 'NODE'), 'https://mega.nz/folder/H#K/file/NODE')
        with self.assertRaises(ValueError):
            mp.parse_link('https://mega.nz/file/abc#def')

    def test_names_and_paths_are_decrypted(self):
        nodes = [node('ROOT', 'X', 'MEGA同步', False), node('TIER', 'ROOT', 'Married to Laffey', False),
                 node('FILE', 'TIER', '[Aak] プラナ🤤.7z', True, 123)]
        rows = {r['handle']: r for r in mp.decrypt_nodes(nodes, b64e(FOLDER_KEY))}
        self.assertEqual(rows['FILE']['path'], 'MEGA同步/Married to Laffey/[Aak] プラナ🤤.7z')
        self.assertTrue(rows['FILE']['is_file'])
        self.assertEqual(rows['FILE']['size'], 123)
        self.assertFalse(rows['TIER']['is_file'])

    def test_node_with_a_foreign_key_first_still_decrypts(self):
        nodes = [node('ROOT', 'X', 'R', False), node('F', 'ROOT', 'name.7z', True, 5, foreign_first=True),
                 node('D', 'ROOT', '?', False, foreign_first=True)]
        rows = {r['handle']: r for r in mp.decrypt_nodes(nodes, b64e(FOLDER_KEY))}
        self.assertEqual(rows['F']['name'], 'name.7z')

    def test_wrong_key_gives_unreadable_names_not_a_crash(self):
        rows = mp.decrypt_nodes([node('ROOT', 'X', 'R', False)], b64e(bytes(16)))
        self.assertEqual(rows[0]['name'], '?')

    def test_list_folder_uses_the_injected_fetch(self):
        asked = []

        def fetch(handle):
            asked.append(handle)
            return [node('ROOT', 'X', 'R', False)]
        rows = mp.list_folder(f'https://mega.nz/folder/H1#{b64e(FOLDER_KEY)}', fetch=fetch)
        self.assertEqual(asked, ['H1'])
        self.assertEqual(rows[0]['name'], 'R')


class LinkStatusTests(unittest.TestCase):
    FILE = 'https://mega.nz/file/AbCdEfGh#keykeykeykeykeykey'
    FOLDER = 'https://mega.nz/folder/AbCdEfGh#keykeykeykeykeykey'

    def test_a_file_link_answering_minus_6_is_taken_down(self):
        self.assertEqual(mp.link_status(self.FILE, fetch_file=lambda h: -6), ('taken_down', -6))

    def test_a_file_link_with_metadata_is_live(self):
        self.assertEqual(mp.link_status(self.FILE, fetch_file=lambda h: {'s': 100, 'at': 'x'}), ('live', None))

    def test_permanent_answers_are_gone_and_others_prove_nothing(self):
        for code in (-9, -16, -8, -15):
            self.assertEqual(mp.link_status(self.FILE, fetch_file=lambda h, c=code: c), ('gone', code))
        for code in (-3, -4, -17, -18):
            self.assertEqual(mp.link_status(self.FILE, fetch_file=lambda h, c=code: c), ('unknown', code))

    def test_no_connection_is_unknown(self):
        def boom(h):
            raise OSError('no route')
        self.assertEqual(mp.link_status(self.FILE, fetch_file=boom), ('unknown', None))

    def test_a_folder_link_is_asked_with_the_listing_and_a_file_tail_does_not_change_that(self):
        asked = []
        self.assertEqual(mp.link_status(self.FOLDER + '/file/NODE12345', fetch_folder=lambda h: asked.append(h) or []), ('live', None))
        self.assertEqual(asked, ['AbCdEfGh'])
        refused = mp.MegaRefused(-6, 'x')

        def gone(h):
            raise refused
        self.assertEqual(mp.link_status(self.FOLDER, fetch_folder=gone), ('taken_down', -6))


if __name__ == '__main__':
    unittest.main()
