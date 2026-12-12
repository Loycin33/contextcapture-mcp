"""No SDK, worker, queue or Engine calls."""

import unittest
from types import SimpleNamespace as Namespace

import bentley as api


class GroupList:
    def __init__(self, photos, posed=0):
        self.photos = photos
        self.posed = posed

    def getNumPhotogroups(self):
        return len(self.photos)

    def getPhotogroup(self, i):
        return Namespace(getPhotoArray=lambda: [self.photos[i]])

    def getNumPhotos(self):
        return len(self.photos)

    def getNumPhotosWithCompletePose_byComponent(self, component):
        return self.posed if component == 1 else 0


class Block:
    def __init__(self, photos, posed=0):
        self.groups = GroupList(photos, posed)
        self.referenced = True
        self.changed = False

    def getPhotogroups(self):
        return self.groups

    def setPositioningLevel(self, level):
        self.referenced = level != "relative"

    def setChanged(self):
        self.changed = True

    def isGeoreferenced(self):
        return self.referenced


def camera(pid, component=0):
    return Namespace(
        id=pid,
        component=component,
        pose=Namespace(center=(1, 2, 3), rotation="R"),
        poseMetadata=Namespace(center=(1, 2, 3), rotation="R"),
        exifData=Namespace(GPSLongitude=42),
    )


def empty_pose():
    return Namespace(center=None, rotation=None)


SDK = Namespace(
    PoseData=empty_pose,
    PoseMetadata=empty_pose,
    PositioningLevel=Namespace(PositioningLevel_relative="relative"),
)


class InputTests(unittest.TestCase):
    def test_false_disables_pose_and_metadata_without_rewriting_exif(self):
        block = Block([camera(7), camera(2)])
        source = api._positioning_source({"use_gps": False})
        self.assertEqual(source, "none")
        api._prepare_poses(SDK, block, source)
        self.assertTrue(block.changed)
        self.assertEqual(api._check_poses(block, source), 0)
        for photo in api._photos(block):
            self.assertEqual(photo.exifData.GPSLongitude, 42)
            for detail in (photo.pose, photo.poseMetadata):
                self.assertIsNone(detail.center)
                self.assertIsNone(detail.rotation)

    def test_stale_pose_after_reopen_denied(self):
        for where in ("pose", "poseMetadata"):
            for key in ("center", "rotation"):
                with self.subTest(where=where, key=key):
                    ph = camera(1)
                    block = Block([ph])
                    api._prepare_poses(SDK, block, "none")
                    setattr(getattr(ph, where), key, "unexpected")
                    with self.assertRaisesRegex(ValueError, "Unexpected"):
                        api._check_poses(block, "none")

    def test_exif_and_explicit_position_precedence(self):
        ph = camera(0)
        block = Block([ph])
        state = {"use_gps": True}
        source = api._positioning_source(state)
        self.assertEqual(source, "exif")
        api._prepare_poses(SDK, block, source)
        self.assertFalse(block.changed)
        self.assertEqual(api._check_poses(block, source), 1)
        state["settings"] = {"survey": {"positions": [{"photo": "public.jpg"}]}}
        self.assertEqual(api._positioning_source(state), "positions")
        api._prepare_poses(SDK, block, "positions")
        with self.assertRaisesRegex(ValueError, "Missing external POS"):
            api._check_poses(block, "positions")
        ph.pose.center = (1, 2, 3)
        ph.poseMetadata.center = (4, 5, 6)
        block.referenced = True
        self.assertEqual(api._check_poses(block, "positions"), 1)

    def test_component_id_mapping_is_not_iteration_index_or_pose_count(self):
        block = Block([camera(5, 1), camera(9, 0), camera(2, 1)], posed=1)
        out = api.sdk_components(block)
        self.assertEqual(out["by_photo_id"], {"2": 1, "5": 1, "9": 0})
        self.assertEqual(out["posed_main_component"], 1)
        self.assertEqual(out["main_component_photos"], 2)
        self.assertEqual(out["unassigned_photos"], 1)
        with self.assertRaisesRegex(ValueError, "Duplicate SDK photo ID"):
            api.sdk_components(Block([camera(5), camera(5, 1)]))


class Task:
    def __init__(self, text=None):
        self.text = text

    def code(self):
        return 10

    def milestone(self):
        return "Processing"

    def hasUserMessage(self):
        return self.text is not None

    def userMessageTitle(self):
        if self.text is None:
            raise AssertionError("Absent title accessed")
        return "Failed"

    def userMessageContent(self):
        if self.text is None:
            raise AssertionError("Absent message accessed")
        return self.text


class FailureTests(unittest.TestCase):
    def test_scan_beyond_100_and_exact_tile_names(self):
        names = ["Tile_+000_+000", "Tile_1", "Tile_10", "Tile_a.b", "Tile_X"]
        rec = Namespace(
            getNumInternalTiles=lambda: len(names),
            getInternalTile=lambda i: Namespace(getName=lambda: names[i]),
        )
        jobs = Namespace(
            Job_failed=1,
            Job_unknown=0,
            Job_unsubmitted=2,
            Job_pending=3,
            Job_running=4,
            Job_completed=5,
            Job_cancelled=6,
        )
        sdk = Namespace(JobStatus=jobs, jobStatusAsString=lambda code: "failed")
        tasks = [Task("Tile_10 and Tile_a.b"), Task("preTile_1 Tile_1-tail Tile_X2 Tile_aZb")]
        tasks.extend(Task() for _ in range(98))
        tasks.append(Task(r"model\Data\Tile_+000_+000\Tile_+000_+000.osgb"))
        job = Namespace(
            getJobStatus=lambda: 1,
            updateJobStatus=lambda: None,
            getJobFailedTasks=lambda: tasks,
            getJobProgress=lambda: 75,
            getJobName=lambda: "job_fake",
            getJobMessage=lambda: "failure",
        )
        status = api.status(sdk, job, rec)
        self.assertEqual(status["failed_tiles"], ["Tile_+000_+000", "Tile_10", "Tile_a.b"])
        self.assertEqual(status["failed_tasks"][0]["code"], "10")
        self.assertEqual(status["failed_tasks"][0]["userMessageContent"], "Tile_10 and Tile_a.b")
        self.assertEqual(len(status["failed_tasks"]), 100)
        self.assertEqual(status["failed_task_count"], 101)
        self.assertEqual(status["unmatched_failed_tasks"], 99)
        self.assertTrue(status["failed_tasks_truncated"])

    def test_empty_failures_and_property_style_diagnostic(self):
        job = Namespace(getJobFailedTasks=list)
        result = api._failures(job, None)
        self.assertEqual(
            result, {"failed_tasks": [], "failed_task_count": 0, "failed_tasks_truncated": False}
        )
        row = api._failed_task(Namespace(code=42, userMessageTitle="Diagnostic"))
        self.assertEqual(row["code"], "42")
        self.assertEqual(row["userMessageTitle"], "Diagnostic")


if __name__ == "__main__":
    unittest.main()
