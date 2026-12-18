"""Add CSV metadata to JPEG files in place for display in MulimgViewer.

The first CSV row names the fields. Column one of each following row is a
JPEG path relative to the CSV directory, or to a directory set with --image-root.
"""

import argparse
import csv
import json
from pathlib import Path

import piexif


def write_metadata(image_path, labels, row):
    metadata = piexif.load(str(image_path))
    fields = dict(zip(labels, [image_path.name, *row[1:]]))
    metadata['0th'][piexif.ImageIFD.ImageDescription] = json.dumps({'MulimgViewer': fields})
    piexif.insert(piexif.dump(metadata), str(image_path))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('csv_file', type=Path)
    parser.add_argument('--image-root', type=Path, help='Directory containing the JPEG files')
    parser.add_argument('--encoding', default='utf-8-sig', help='CSV encoding, for example cp936')
    args = parser.parse_args()
    csv_file = args.csv_file.resolve(strict=True)
    image_root = args.image_root.resolve(strict=True) if args.image_root else csv_file.parent

    with csv_file.open(newline='', encoding=args.encoding) as stream:
        reader = csv.reader(stream)
        labels = next(reader, [])
        if not labels:
            parser.error('The CSV must contain a header')
        for row in reader:
            if not row:
                continue
            if len(row) != len(labels):
                parser.error(f'CSV line {reader.line_num} has the wrong number of fields')
            image = (image_root / row[0]).resolve()
            if not image.is_relative_to(image_root) or image.suffix.lower() not in {'.jpg', '.jpeg'}:
                parser.error(f'CSV line {reader.line_num} must reference a JPEG inside {image_root}')
            write_metadata(image, labels, row)


if __name__ == '__main__':
    main()
