import unittest
from io import BytesIO
from unittest.mock import MagicMock, patch

from werkzeug.datastructures import FileStorage

from services import miniprogram_moment_image_service as service


def make_file(filename: str, content_type: str = "image/jpeg") -> FileStorage:
    return FileStorage(stream=BytesIO(b"image-bytes"), filename=filename, content_type=content_type)


class MiniProgramMomentImageServiceTest(unittest.TestCase):
    def test_grid_and_original_emoji_image_are_not_public(self):
        task_id = 'a' * 32
        for filename, task_exists in [('emoji-grid-' + task_id + '.png', False),
                                       ('guzi-' + task_id + '.jpg', True)]:
            with self.subTest(filename=filename):
                cursor = MagicMock()
                cursor.fetchone.side_effect = [{'original_filename': filename}, {'1': 1} if task_exists else None]
                conn = MagicMock()
                conn.cursor.return_value.__enter__.return_value = cursor
                manager = MagicMock()
                manager.__enter__.return_value = conn
                with patch.object(service, 'init_miniprogram_moment_image_tables'), patch.object(service, '_connect_app', return_value=manager):
                    with self.assertRaises(LookupError):
                        service.get_moment_image('b' * 32)

    def test_upload_file_accepts_supported_image(self):
        original, suffix, content_type = service._normalize_upload_file(make_file("cat.jpg"))
        self.assertEqual(original, "cat.jpg")
        self.assertEqual(suffix, ".jpg")
        self.assertEqual(content_type, "image/jpeg")

    def test_upload_file_rejects_unknown_extension(self):
        with self.assertRaisesRegex(ValueError, "仅支持"):
            service._normalize_upload_file(make_file("cat.txt", "text/plain"))

    def test_upload_file_rejects_wrong_content_type(self):
        with self.assertRaisesRegex(ValueError, "仅支持"):
            service._normalize_upload_file(make_file("cat.jpg", "text/plain"))

    def test_upload_file_accepts_octet_stream_with_image_extension(self):
        original, suffix, content_type = service._normalize_upload_file(make_file("cat.jpg", "application/octet-stream"))
        self.assertEqual(original, "cat.jpg")
        self.assertEqual(suffix, ".jpg")
        self.assertEqual(content_type, "image/jpeg")

    def test_user_id_is_required(self):
        with self.assertRaisesRegex(ValueError, "user_id 不能为空"):
            service._clean_user_id("")

    def test_safe_segment_removes_path_chars(self):
        self.assertEqual(service._safe_segment("../u/1"), "u_1")


if __name__ == "__main__":
    unittest.main()
