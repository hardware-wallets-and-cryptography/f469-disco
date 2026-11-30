import gc
from unittest import TestCase
from bcur import bcur_encode, bcur_decode


def sample(n):
    return bytes((i * 7 + 3) & 0xFF for i in range(n))


def flip(data, pos):
    """Replace char at pos with a different valid (upper case) bech32 char"""
    b = bytearray(data)
    b[pos] = ord("Q") if b[pos] != ord("Q") else ord("P")
    return bytes(b)


class BCURTest(TestCase):
    def test_roundtrip_all_sizes(self):
        # sizes around the 5-byte chunk and CBOR length-prefix boundaries.
        # 65536 takes the 4-byte length path with the non-standard 0x60 header
        # (see test_invalid_cbor_prefix_is_rejected): a round trip only shows
        # that encoder and decoder agree, not that the CBOR is standard
        for size in (4, 5, 6, 9, 10, 23, 24, 100, 255, 256, 257, 1000, 65535, 65536):
            # the 64 KiB cases need large contiguous blocks in a ~2 MiB heap,
            # so don't depend on what earlier tests left behind
            gc.collect()
            data = sample(size)
            for cbor in (True, False):
                for upper in (True, False):
                    enc, chk = bcur_encode(data, upper=upper, cbor=cbor)
                    self.assertEqual(bcur_decode(enc, chk, cbor=cbor), data)

    def test_case(self):
        data = sample(50)
        upper, chk = bcur_encode(data, upper=True)
        lower, _ = bcur_encode(data, upper=False)
        self.assertEqual(upper.decode(), lower.decode().upper())
        self.assertEqual(bcur_decode(lower, chk), data)

    def test_trailing_newline_is_ignored(self):
        data = sample(50)
        enc, chk = bcur_encode(data)
        self.assertEqual(bcur_decode(enc + b"\n", chk), data)
        self.assertEqual(bcur_decode(enc + b"\r\n", chk), data)

    def test_any_single_char_corruption_is_rejected(self):
        data = sample(60)
        enc, chk = bcur_encode(data)
        for pos in range(len(enc)):
            with self.assertRaises(ValueError) as cm:
                bcur_decode(flip(enc, pos), chk)
            # the first char holds the top 5 bits of the CBOR header; flipping
            # it to Q/P turns the header into 0x0X, which is rejected before
            # the bech32 checksum is checked
            expected = "Invalid CBOR encoding" if pos == 0 else "Invalid bech32 checksum"
            self.assertEqual(str(cm.exception), expected)

    def test_truncated_or_extended_is_rejected(self):
        data = sample(100)
        enc, chk = bcur_encode(data)
        for bad in (enc[:-1], enc[:-6], enc[:-7], enc + b"QQQQ", b""):
            with self.assertRaises(ValueError) as cm:
                bcur_decode(bad, chk)
            self.assertEqual(str(cm.exception), "Invalid bech32 checksum")

    def test_invalid_characters_are_rejected(self):
        # "1", "b", "i", "o" are not in the bech32 charset in either case;
        # whitespace, punctuation and non-ASCII bytes are never valid
        bad_chars = b"1bBiIoO! \t\x00\xff"
        for upper in (True, False):
            enc, chk = bcur_encode(sample(100), upper=upper)
            n = len(enc)
            # data chars, the last data char, the first checksum char and the
            # last one, which for this size is read by the separate checksum
            # loop with its own copy of the check (bcur.py:135-147)
            for pos in (0, 5, n // 2, n - 7, n - 6, n - 1):
                for ch in bad_chars:
                    bad = enc[:pos] + bytes([ch]) + enc[pos + 1 :]
                    with self.assertRaises(ValueError) as cm:
                        bcur_decode(bad, chk)
                    self.assertEqual(str(cm.exception), "Invalid character %d" % ch)
            # \r and \n are accepted only as terminators: inside the data they
            # end it early, so the bech32 checksum fails
            for nl in (b"\n", b"\r"):
                with self.assertRaises(ValueError) as cm:
                    bcur_decode(enc[:5] + nl + enc[5:], chk)
                self.assertEqual(str(cm.exception), "Invalid bech32 checksum")

    def test_checksum_mismatch_is_rejected(self):
        data = sample(100)
        enc, chk = bcur_encode(data)
        one_bit_off = bytearray(data)
        one_bit_off[50] ^= 1
        # hashes of longer data and of same-length data one bit apart
        for other in (sample(101), bytes(one_bit_off)):
            other_chk = bcur_encode(other)[1]
            with self.assertRaises(ValueError) as cm:
                bcur_decode(enc, other_chk)
            self.assertEqual(str(cm.exception), "Checksum mismatch")
        # corrupted hash itself is rejected by its own bech32 checksum
        with self.assertRaises(ValueError) as cm:
            bcur_decode(enc, flip(chk, 3))
        self.assertEqual(str(cm.exception), "Invalid bech32 checksum")

    def test_invalid_cbor_prefix_is_rejected(self):
        # the decoder accepts only the byte-string headers bcur_encode writes
        # (bcur.py:101-116, :198-205): 0x40-0x57 for short data, 0x58/0x59 for
        # a 1/2-byte length and 0x60 for a 4-byte one. Standard CBOR uses 0x5A
        # for a 4-byte length - update this set if the codec switches to it.
        # Not covered: a supported header whose length doesn't match the data
        # is accepted when no hash is given - the output is cut short or
        # padded with decoded bech32 checksum chars (bcur.py:117-125)
        supported = set(range(0x40, 0x5A)) | {0x60}
        payload = sample(20)
        for header in range(256):
            if header in supported:
                continue
            # valid bech32 whose first byte is not a supported header
            enc, _ = bcur_encode(bytes([header]) + payload, cbor=False)
            with self.assertRaises(ValueError) as cm:
                bcur_decode(enc, cbor=True)
            self.assertEqual(str(cm.exception), "Invalid CBOR encoding")
