# The .yxdb formats

Alteryx writes two unrelated layouts under the `.yxdb` extension. The reader tells them apart by the first bytes:
`Alteryx Database File` is the classic engine's (E1), `Alteryx e2 Database file` the AMP engine's (E2).

# E1 (classic engine)

Alteryx published a reader for this layout (OpenYXDB); the `yxdb` packages follow it. Values below were checked
against `yxdb` on 92 files of Alteryx's sample data, with every value equal.

| Part | Layout |
|---|---|
| Header | 512 bytes. `Alteryx Database File` at 0; u32 at 80: metadata length in UTF-16 characters; u64 at 88: spatial index offset (0 if none); u64 at 96: block index offset; i64 at 104: record count |
| Metadata | UTF-16LE XML right after the header, with the same `<RecordInfo>` as E2 |
| Blocks | u32 length, then that many bytes; bit 31 of the length means stored uncompressed, otherwise LZF. Decompressed blocks form one record stream, and a record can continue into the next block |
| End of records | after the header's record count. The last record ends its block; in files with SpatialObj fields, spatial-index blocks follow it before the spatial index offset |
| Block index | u32 count and a u64 offset per block (not needed for reading in order) |

A record is a fixed-width part, every field at a fixed offset, and, when the schema has variable-length fields, a
u32 length followed by that many bytes of values.

| Type | Fixed part |
|---|---|
| Bool | 1 byte: 0 false, 1 true, 2 null |
| Byte, Int16, Int32, Int64 | 1, 2, 4, 8 bytes little-endian (Byte unsigned, others signed), then a null-flag byte |
| Float, Double | 4 or 8 bytes IEEE 754, then a null-flag byte |
| String | `size` bytes of Latin-1 text, cut at the first zero byte, then a null-flag byte |
| WString | `2 × size` bytes of UTF-16LE, cut at the first zero character, then a null-flag byte |
| FixedDecimal | `size` bytes of decimal text, then a null-flag byte |
| Date, DateTime, Time | `YYYY-MM-DD` (10), `YYYY-MM-DD HH:MM:SS` (19), `HH:MM:SS` (8) as text, then a null-flag byte |
| V_String, V_WString, Blob, SpatialObj | a 4-byte slot (below); V_String is Latin-1, V_WString UTF-16LE |

A variable-length slot holds 0 (empty), 1 (null), up to 3 bytes inline with their count in the top four bits, or
the offset of the value from the start of the slot. At that offset, an odd first byte is a one-byte header
(`length × 2 + 1`); otherwise a u32 holds `length × 2`.

# E2 (AMP engine)

What this reader assumes, and the evidence for it. Alteryx has not published this format: everything here comes
from public files on GitHub (the corpus in `corpus/manifest.json`). SigilYX's
[SPECIFICATION-E2.md](https://github.com/Sigilweaver/SigilYX/blob/main/SPECIFICATION-E2.md) was the starting point;
where this document disagrees with it, the section says so and gives the file that decides it.

Status words: **confirmed** means every corpus file that uses the feature decodes with it and an independent check
agrees; **observed** means corpus files decode with it but nothing independent checks the values; **guessed** means
no corpus file uses it.

## Container

| Part | Layout | Status |
|---|---|---|
| Header | 100 bytes: `Alteryx e2 Database file` padded with spaces to 64 bytes, two constant u32s, 24 zero bytes, then a u32 at offset 96 giving the metadata length in bytes | confirmed |
| Metadata | UTF-8 XML right after the header: `<RecordInfo>` with one `<Field name type size scale>` per column | confirmed |
| Blocks | a type byte, then a block (below), repeated | confirmed |
| End | a `0x00` byte, then a footer ending in `YXE2` (not needed for reading) | confirmed |

Block types:

| Byte | Block | Layout |
|---|---|---|
| `0x02` | records | u32 size, then `0x0A` and a raw Snappy block of that many bytes |
| `0x01` | one large value (blob) | u32 size, u32 uncompressed size, 16 bytes (likely a hash), then `0x0A` + Snappy |
| `0x03`, `0x04` | spatial index | u32 size, then size + 4 bytes; skipped |

A decompressed record block is: u32 (decompressed length − 8), u32 record count, u32 size of record 0, record 0,
then for every further record a u32 size followed by the record. Bit 31 of a size is a flag (the record refers to a
blob block) and is not part of the size. The reader checks that the records use the whole block.

## Records

Fields follow each other in schema order with no separators, so one misread field shifts every field after it.
That is why the reader insists that a record decodes to exactly its size, and raises otherwise.

A record may stop before its last fields; those fields are null (**guessed**: the reader accepts it, but under the
rules below no record in the corpus stops early).

Every value starts with a prefix byte, and a null is one type-specific byte (table at the end). The reader accepts
only the prefixes listed here for each type and raises on any other. Across the corpus's 4.99 million records no
value uses another prefix; in particular no null is written as `0x00` or as some other byte below the type's value
prefixes, which earlier versions of this reader accepted and which let a misread field pass as a null.

### Integers (Byte, Int16, Int32, Int64): the rule this reader changes

| Prefix | Value |
|---|---|
| `0x06` | 0 |
| `0x07` | 1 byte, **unsigned** (0–255) |
| `0x08` | 2 bytes, signed |
| `0x09` | 4 bytes, signed |
| `0x0A` | 8 bytes, signed |
| `0x49` (Int32), `0x4A` (Int64), `0x47` (Byte), `0x45` (Int16) | null; seen for Int32 and Int64 only |

The writer picks the narrowest width per value: 1 byte for 0–255, otherwise the smallest signed width that holds it.
**Confirmed** for zero, 1-byte, positive 2- and 4-byte and negative 2-byte values: about 7.2 million integers in 76
corpus files. **Not seen**: negative 4-byte values and any 8-byte value; they follow from the same rule but no public
file tests them.

SigilYX's spec says instead that the byte count is `prefix − 6` ("base 6") in some files and `prefix − 5` ("base 5")
in others, with no flag to tell them apart, and that readers must guess. The evidence against it:

- `FL-Marine/Alteryx-Work-Flows EPL_2018_alteryx.yxdb`, record 6: `Annual_Salary_GBP` is `09 c0 cd 17 00` (4 bytes,
  1,560,000) and `Weekly_Salary_GBP` in the same record is `08 30 75` (2 bytes, 30,000). No single base fits both.
  Every player's annual salary is exactly 52 × the weekly one.
- `etiennebert/forest_club ..._State_GTAP_AEZ_limited.yxdb`: `09 1c dc 00 00` is 56,348 in 4 bytes, although it fits
  in 2 unsigned bytes. It does not fit in 2 *signed* bytes (max 32,767), which is why the writer went to 4.
- Under this rule, all 16 corpus files that sigilyx 0.4.2 refuses decode exactly: 10 refused for "ambiguous Int32
  framing", 4 for leftover bytes, 2 for a schema or prefix mismatch.

Signedness is checked independently. `habramsohn/MSBA-Portfolio ... Task1Output.yxdb` stores four money columns as
integers, made by parsing text such as `-54,509.8` up to the first comma. `relee713/alteryx Task1Output.yxdb` holds
the same 13,101 rows with those columns as Doubles. Reading 2-byte values as signed matches the Doubles on every
row of all four columns; reading them as unsigned (as sigilyx 0.4.2 does, giving 65,482 for −54) matches 2,001 rows
of one column and 1,491 of another.

The spec's "date flag byte" (a `0x00` before the first Date field in some files) is not needed either: with this
integer rule every corpus file decodes without it, so the byte it explained was most likely the fourth byte of a
`0x09` integer read as three.

### Other fixed types

| Type | Encoding | Null | Status |
|---|---|---|---|
| Bool | `0x14` false, `0x15` true | `0x43` (guessed: no Bool is null in the corpus) | confirmed: relee713 Task3 `Readmit` equals `Sequence ID > 1` on all 8,365 rows |
| Double | `0x06` is 0.0; otherwise `0x0C` and the 8 bytes of an IEEE 754 double, little-endian | `0x4C`; `0x48` guessed | confirmed (`0x4C` is the null in CityBike); 4.4 million values use only these three prefixes |
| Float | `0x06` is 0.0; otherwise `0x0B` and the 4 bytes of an IEEE 754 single | `0x4B` | confirmed: habramsohn's Float ICD codes equal float32 of relee713's text codes for the same 13,101 rows; the 702 `0x06` values of `Balance` in `Muruganandanj/BANK-CUSTOMER-CHURN-ALTERYX PREDCITIONS.yxdb` are 0 in the `Customer-Churn-Records.csv` beside it, and its other 1,298 values equal float32 of the CSV |
| Date | `0x0D` and 3 bytes, unsigned: days since 1899-12-30 | `0x4D` | confirmed: pcard dates equal the text they were parsed from (1,012,364 rows); CityBike birthdays equal their year, month and day columns |
| DateTime | `0x0E` and 6 bytes, unsigned, 48 bits: days since 1899-12-30 in the top 24, centiseconds since midnight in the bottom 24 | `0x4E` (guessed: no DateTime is null in the corpus) | confirmed: equals the email header text in parsedData (26,751 rows); CityBike stop − start equals the trip duration |
| Time | guessed as `0x0F` and 3 bytes of centiseconds since midnight | `0x4F` | **guessed** |
| FixedDecimal | `0x04`, a digit-count byte P, a sign/scale byte (bit 7 sign, low 7 bits scale), then `P // 2 + 1` bytes of packed BCD of which the first `P + 1` digits count | `0x4C` (guessed: no FixedDecimal is null in the corpus) | confirmed: Profit = (Sale Price − Cost per Item) × Quantity on all 1,500 rows of kumarritik24's orders |

Earlier versions read Double, Float, Date and DateTime as `prefix − base` bytes with trailing zero bytes stripped,
and took Float's zero to be `0x07`. Every such value in the corpus has the one width above, so other widths are
refused, and `0x06` is zero for Float as it is for Double and the integers.

### Strings and binary values

| Prefix | String, WString, V_String, V_WString | Blob | SpatialObj |
|---|---|---|---|
| `0x80 \| n` | n bytes inline | n bytes inline | n bytes inline |
| long inline | `0x01` + u16 length | `0x02` + u16 length | `0x03` + u16 length |
| in a blob block | `0x11` + u64 file offset | `0x12` + u64 file offset | `0x13` + u64 file offset |
| null | `0x41` | `0x41`, `0x43` (guessed) | `0x43`; `0x41` guessed |

A value in a blob block is the whole decompressed block.

Text is UTF-8 for every string type, wide or narrow; bytes that are not UTF-8 raise. SpatialObj values are Alteryx's
ESRI-shape bytes, returned as they are. **Confirmed**: Blob values stored in blob blocks are complete PNG images with
valid chunk checksums (24 images); SpatialObj points equal the Latitude/Longitude columns beside them (200,000 rows
of Tree_Survey_2018) and Maine's county polygons lie inside Maine. Strings in blob blocks: the 37,048-character
`Input` of `AkimasaKajitani/AdventOfCode 2015_12_input.yxdb` parses as JSON, and `DownloadData` in
`ashercurtis/ACCTG521_Labs Tesla_10K-Alteryx.yxdb` is one complete 15.5 MB `<SEC-DOCUMENT>`. Earlier versions read
the reference as a u32 offset and a u32 length; that second word is 0 in both files, so both came back empty.

### Type-specific null bytes

Seen in the corpus: V_String/V_WString `0x41`, SpatialObj `0x43`, Int32 `0x49`, Int64 `0x4A`, Float `0x4B`, Double
`0x4C`, Date `0x4D`.

Accepted but never seen (**guessed**, as `0x40` plus Alteryx's type code): Bool `0x43`, Int16 `0x45`, Byte `0x47`,
Double `0x48`, FixedDecimal `0x4C`, DateTime `0x4E`, Time `0x4F`, Blob `0x41` and `0x43`, SpatialObj `0x41`.

The bytes that are seen also fit another reading: `0x40` plus the prefix of the type's widest value (Int32 `0x09`,
Int64 `0x0A`, Float `0x0B`, Double `0x0C`, Date `0x0D`; strings and SpatialObj with their long-inline prefixes
`0x01` and `0x03`). That reading explains why Double's null is `0x4C` and not `0x48`, and it predicts `0x48` for
Int16 and `0x42` for Blob, which the reader refuses. No corpus file decides it.

## Unknown

- Time and WString: no corpus file has them.
- Negative 4-byte and any 8-byte integers: no corpus file has them.
- Nulls of Bool, Byte, Int16, FixedDecimal, DateTime, Time and Blob: no corpus file has one (see above).
- The length at which a string moves from `0x01` + u16 to a blob block: the two blob-block strings in the corpus
  are 37,048 and 15,527,801 bytes long.
- The footer's fields beyond the `YXE2` magic, and the 16 bytes in a blob block header.
- The spatial index blocks' contents.
