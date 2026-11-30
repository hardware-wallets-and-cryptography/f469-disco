import sys
from unittest import TestCase
from io import BytesIO, StringIO
from microur.encoder import UREncoder
from microur.decoder import URDecoder
from microur.util import bytewords, cbor
from microur.util.fountain import choose_fragments

PART_LEN = 100

# The decoder rejects bad input mostly with bare `assert`s, so most rejection
# tests expect AssertionError. They only protect the device because the
# firmware is frozen without optimisation (freeze() defaults to opt=0 and
# manifests/ don't override it); compiled with -O, these checks would be
# removed.


def sample(n):
    return bytes((i * 13 + 5) & 0xFF for i in range(n))


def encoder(data, part_len=PART_LEN):
    return UREncoder("crypto-psbt", BytesIO(data), part_len=part_len)


def cbor_wrap(data):
    return cbor.encode_uint(len(data), cbor.CBOR_BYTES) + data


def result(decoder):
    with decoder.result() as f:
        return f.read()


def parts_of(enc):
    if enc.seq_len == 1:
        return [enc.get_part(0)]
    return [enc.next_part() for _ in range(enc.seq_len)]


def decode(parts):
    dec = URDecoder()
    for p in parts:
        if dec.process_part(p):
            break
    return dec


def fragments(enc, idx):
    """
    Indexes of the pure fragments mixed into part `idx`. Uses the same
    choose_fragments as the encoder and decoder, so the fountain tests check
    self-consistency, not interoperability with other UR implementations.
    """
    return choose_fragments(idx + 1, enc.seq_len, enc.checksum)


def assert_completes_on_last(test, parts, expected):
    """Decoder must complete exactly on the last part and return `expected`"""
    dec = URDecoder()
    for p in parts[:-1]:
        test.assertFalse(dec.process_part(p))
    test.assertTrue(dec.process_part(parts[-1]))
    test.assertEqual(result(dec), expected)


def failing_function(e):
    """Name of the function that raised `e`, from its traceback"""
    out = StringIO()
    sys.print_exception(e, out)
    frames = [l for l in out.getvalue().split("\n") if l.strip().startswith("File ")]
    return frames[-1].rsplit(" in ", 1)[-1].strip()


def replace_byte(part, pos):
    """Replace the byteword at char `pos` with the one of a different byte"""
    byte = bytewords.decode(part[pos : pos + 2])[0]
    out = BytesIO()
    bytewords.stream_encode(BytesIO(bytes([byte ^ 1])), 1, out)
    return part[:pos] + out.getvalue().decode() + part[pos + 2 :]


class MicroURTest(TestCase):
    def test_roundtrip_all_sizes(self):
        # the 2-byte CBOR prefix takes room in the 100-byte part, so 98 bytes
        # is the largest single-part message and 99 the smallest multipart one
        self.assertEqual(encoder(sample(98)).seq_len, 1)
        self.assertEqual(encoder(sample(99)).seq_len, 2)
        for size in (1, 10, 50, 98, 99, 100, 101, 250, 1000, 3000):
            data = sample(size)
            enc = encoder(data)
            dec = decode(parts_of(enc))
            self.assertTrue(dec.is_complete)
            if enc.seq_len > 1:
                self.assertEqual(dec.progress, 1.0)
            self.assertEqual(result(dec), cbor_wrap(data))

    def test_fountain_recovers_when_parts_are_lost(self):
        data = sample(500)
        enc = encoder(data)
        n = enc.seq_len
        for lost in range(n):
            # the first fountain part mixing the lost fragment with others
            idx = next(
                i
                for i in range(n, n + 100)
                if lost in fragments(enc, i) and len(fragments(enc, i)) > 1
            )
            pure = [enc.get_part(i) for i in range(n) if i != lost]
            mixed = enc.get_part(idx)
            # the lost fragment is only recoverable by XOR-ing the mixed part
            # with the pure ones - both when it arrives last (reduced by the
            # known parts, fountain.py:58) and first (reduced by the parts that
            # follow, fountain.py:65). process_part only tracks the sets; the
            # XOR itself runs in result() (decoder.py:108-125), hence the
            # check of the decoded data.
            assert_completes_on_last(self, pure + [mixed], cbor_wrap(data))
            assert_completes_on_last(self, [mixed] + pure, cbor_wrap(data))

    def test_parts_in_any_order(self):
        data = sample(500)
        enc = encoder(data)
        # the orders below are written for 6 parts
        self.assertEqual(enc.seq_len, 6)
        # fragments must be assembled by index, not by arrival order
        for order in ((5, 4, 3, 2, 1, 0), (3, 0, 5, 1, 4, 2)):
            parts = [enc.get_part(i) for i in order]
            assert_completes_on_last(self, parts, cbor_wrap(data))

    def test_single_part_progress_is_zero_known_issue(self):
        """
        KNOWN ISSUE: `progress` stays 0.0 for a completed single-part UR.

        The single-part branch of `read_part`
        (libs/common/microur/decoder.py:49-58) marks the decoder complete but
        never adds anything to `part_sets`, while `progress`
        (libs/common/microur/decoder.py:131-144) is computed only from
        `part_sets`. Multipart URs are not affected.

        Expected behaviour is 1.0 - when fixed, change the assertion below.
        """
        enc = encoder(sample(50))
        self.assertEqual(enc.seq_len, 1)
        dec = decode(parts_of(enc))
        self.assertTrue(dec.is_complete)
        self.assertEqual(dec.progress, 0)

    def test_duplicate_parts_do_not_complete_the_decode(self):
        data = sample(500)
        enc = encoder(data)
        n = enc.seq_len
        # n parts arrive, but the last one repeats a known fragment
        parts = [enc.get_part(i) for i in range(n - 1)] + [enc.get_part(n - 2)]
        dec = URDecoder()
        for p in parts:
            self.assertFalse(dec.process_part(p))
        self.assertFalse(dec.is_complete)
        # progress counts distinct fragments only
        self.assertEqual(dec.progress, round((n - 1) / n, 2))
        with self.assertRaises(RuntimeError):
            dec.result()
        # the missing fragment completes it, and duplicates did not corrupt it
        self.assertTrue(dec.process_part(enc.get_part(n - 1)))
        self.assertEqual(result(dec), cbor_wrap(data))

    def test_result_before_complete_is_rejected(self):
        dec = URDecoder()
        with self.assertRaises(RuntimeError) as cm:
            dec.result()
        self.assertEqual(str(cm.exception), "Decoding is not complete")
        dec.process_part(encoder(sample(500)).get_part(0))
        with self.assertRaises(RuntimeError) as cm:
            dec.result()
        self.assertEqual(str(cm.exception), "Decoding is not complete")

    def test_single_part_corruption_is_rejected(self):
        part = encoder(sample(50)).get_part(0)
        # skip the "UR:CRYPTO-PSBT/" prefix, flip a payload char
        b = bytearray(part.encode())
        b[20] = ord("A") if b[20] != ord("A") else ord("B")
        with self.assertRaises(AssertionError):
            URDecoder().process_part(bytes(b))

    def test_parts_of_different_messages_are_not_mixed(self):
        data = sample(500)
        a = encoder(data)
        # same length: same seq_len, msg_len and payload_len, so only the
        # message checksum tells them apart (libs/common/microur/decoder.py:68)
        same_len = encoder(bytes(b ^ 0xFF for b in data))
        # different length: seq_len and msg_len differ as well
        other_len = encoder(sample(450))
        # same message at another QR density: only seq_len and payload_len differ
        other_density = encoder(data, part_len=200)
        self.assertEqual(
            (a.seq_len, a.msg_len), (same_len.seq_len, same_len.msg_len)
        )
        self.assertNotEqual(a.checksum, same_len.checksum)
        self.assertEqual(
            (a.msg_len, a.checksum), (other_density.msg_len, other_density.checksum)
        )
        self.assertNotEqual(a.seq_len, other_density.seq_len)
        dec = URDecoder()
        dec.process_part(a.get_part(0))
        # AssertionError doesn't say which check fired. Only `same_len` pins
        # the checksum check; the others would be caught by several checks -
        # here the seq_len and payload_len checks back each other up.
        for other in (same_len, other_len, other_density):
            with self.assertRaises(AssertionError):
                dec.process_part(other.get_part(1))
        # a rejected part leaves no trace, because the header checks
        # (decoder.py:61-70) run before the part is stored (:72-76), so the
        # original message still decodes
        for i in range(1, a.seq_len - 1):
            self.assertFalse(dec.process_part(a.get_part(i)))
        self.assertTrue(dec.process_part(a.get_part(a.seq_len - 1)))
        self.assertEqual(result(dec), cbor_wrap(data))

    def test_different_ur_type_is_rejected(self):
        enc = encoder(sample(500))
        dec = URDecoder()
        dec.process_part(enc.get_part(1))
        other = enc.get_part(2).replace("CRYPTO-PSBT", "CRYPTO-ACCOUNT")
        with self.assertRaises(AssertionError):
            dec.process_part(other)

    def test_malformed_input_is_rejected(self):
        part = encoder(sample(500)).get_part(1)
        prefix = "UR:CRYPTO-PSBT/2-6/"
        self.assertTrue(part.startswith(prefix))
        cbor_start = len(prefix)
        # each case breaks one field of a valid part, so only the check for
        # that field can fire; the traceback confirms the function it is in
        cases = (
            ("no UR: prefix", "XR" + part[2:], AssertionError, "decode_hrp"),
            ("no / after the type", prefix[:14], AssertionError, "decode_hrp"),
            (
                "sequence with 3 fields",
                part.replace("/2-6/", "/2-6-1/"),
                AssertionError,
                "decode_hrp",
            ),
            # not an AssertionError: callers must catch ValueError as well
            (
                "non-numeric sequence",
                part.replace("/2-6/", "/a-6/"),
                ValueError,
                "<listcomp>",
            ),
            (
                "seq_num differs from the CBOR header",
                part.replace("/2-6/", "/3-6/"),
                AssertionError,
                "read_part",
            ),
            (
                "seq_len differs from the CBOR header",
                part.replace("/2-6/", "/2-7/"),
                AssertionError,
                "read_part",
            ),
            (
                "CBOR header is not a 5-element array",
                part[:cbor_start] + "AA" + part[cbor_start + 2 :],
                AssertionError,
                "_read_header",
            ),
            ("odd number of byteword chars", part[:-1], AssertionError, "decode_write"),
        )
        for label, bad, exc, func in cases:
            try:
                URDecoder().process_part(bad)
            except Exception as e:
                self.assertIsInstance(e, exc, label)
                self.assertEqual(failing_function(e), func, label)
            else:
                self.fail(label + ": accepted")

    def test_multipart_corruption_is_not_detected_known_issue(self):
        """
        KNOWN ISSUE: a corrupted multipart part is accepted, and the decoder
        completes with wrong data.

        Every part ends with a CRC32 of its header and payload
        (libs/common/microur/encoder.py:118-122) and every header carries the
        CRC32 of the whole message, but decode_write
        (libs/common/microur/util/ur.py:54-73) stops after `payload_len` bytes
        without reading the part CRC, and _combine
        (libs/common/microur/decoder.py:108-125) never compares the result
        with the message checksum. Single-part URs are checked
        (libs/common/microur/util/bytewords.py:82).

        Expected behaviour: process_part rejects these parts, or result()
        fails the message checksum - when fixed, change the assertions below.
        """
        data = sample(500)
        enc = encoder(data)
        part = enc.get_part(2)
        # the part CRC is the last 4 bytes, 8 chars
        crc_start = len(part) - 8
        payload_flipped = replace_byte(part, crc_start - 20)
        for bad in (
            payload_flipped,
            replace_byte(part, len(part) - 2),  # part CRC corrupted
            part[:crc_start],  # part CRC missing
        ):
            # no error, just not complete yet
            self.assertFalse(URDecoder().process_part(bad))
        parts = parts_of(enc)
        parts[2] = payload_flipped
        dec = decode(parts)
        self.assertTrue(dec.is_complete)
        self.assertNotEqual(result(dec), cbor_wrap(data))

    def test_encoder_supports_only_crypto_psbt(self):
        with self.assertRaises(NotImplementedError):
            UREncoder("crypto-account", BytesIO(b"abc"))
