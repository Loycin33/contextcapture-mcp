"""Offline survey QA tests. No Bentley process or queue is accessed."""
import json
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from survey_qa import (
    describe_crs, inspect_at, inspect_gcp_list, inspect_photos, point_residuals,
    recommend, transform_xy, verify_coordinates,
)
from survey_spatial import read_pos, suggested_utm


def detail(result):
    return json.loads(Path(result["detail"]).read_text(encoding="utf-8"))


def write_synthetic(tmp_path):
    rng = np.random.default_rng(1)
    target = rng.integers(0, 255, (320, 720), dtype="uint8")
    paths = []
    for i, ext in enumerate(("png", "tif", "jpg")):
        f = tmp_path / f"photo_{i}.{ext}"
        Image.fromarray(target[:, 100*i:100*i+480]).save(f)
        paths.append(f)
    return paths


def test_inspect_full_decode_and_measure_overlap_without_exif(tmp_path):
    images = write_synthetic(tmp_path)
    results = inspect_photos(images, tmp_path / "检查")
    rows = detail(results)
    assert results["gate_passed"] and results["gps"] == 0 and results["suggested_srs"] is None
    assert results["photos"] == results["decoded"] == results["unique"] == 3
    assert results["overlap_pairs"] == 2
    assert results["median_overlap_pct"] == pytest.approx(100 * 380 / 480, abs=1)
    assert {r["format"] for r in rows["photos"]} == {"TIFF", "JPEG", "PNG"}
    assert rows["route"]["status"] == "incomplete_positions"
    assert recommend(results, 20, 6, 20)["tile_size"] is None


def test_duplicate_and_corrupt_and_dark_and_light(tmp_path):
    files = write_synthetic(tmp_path)
    dup, bad = tmp_path / "same.jpg", tmp_path / "truncated.jpg"
    original = files[-1].read_bytes()
    dup.write_bytes(original)
    bad.write_bytes(original[:len(original)//2])
    white, black = tmp_path / "white.jpg", tmp_path / "black.jpg"
    Image.new("RGB", (256, 256), "white").save(white)
    Image.new("RGB", (256, 256), "black").save(black)
    result = inspect_photos([*files, dup, bad, white, black], tmp_path / "report")
    assert result["duplicates"] == result["corrupt"] == 1
    assert result["exposure_candidates"] == result["blur_candidates"] == 2
    assert not result["gate_passed"]
    assert detail(result)["photos"][3]["duplicate_of"] == files[-1].name
    assert files[-1].read_bytes() == original


def test_distinguish_16bit_greyscale_from_unsupported_multichannel_and_multiframe(tmp_path):
    pixels = np.full((32, 32), 32768, dtype="uint16")
    images = [tmp_path/f"{n}.{ext}" for n, ext in enumerate(["png", "tif", "png", "tif", "tif", "tiff"])]
    for i in range(4):
        data = pixels if i < 2 else np.repeat(pixels[:, :, None], 3, axis=2)
        ok, encoded = cv2.imencode(images[i].suffix, data)
        assert ok
        images[i].write_bytes(encoded.tobytes())
    mono = Image.fromarray(pixels)
    mono.save(images[4], save_all=True, append_images=[mono])
    Image.fromarray(pixels.astype("float32")).save(images[5])
    result = inspect_photos(images, tmp_path / "report")
    assert result["decoded"] == 2
    rows = detail(result)["photos"]
    for row in rows[:2]:
        assert row["mean_luma"] == 128 and "REVIEW_16BIT_RANGE" in row["flags"]
    assert result["corrupt"] == 0 and result["unsupported"] == 4
    assert all("UNSUPPORTED_RASTER" in row["flags"] for row in rows[2:])


def test_empty_and_repeated_path(tmp_path):
    with pytest.raises(ValueError):
        inspect_photos([], tmp_path)
    with pytest.raises(ValueError):
        inspect_photos([tmp_path/"x.jpg"]*2, tmp_path)


def test_pos_registration_analysis_only(tmp_path):
    images = write_synthetic(tmp_path)
    csv = tmp_path/"pos.csv"
    csv.write_text("file,longitude,latitude,altitude\n" +
                   "".join(f"{p.name},-81.70{i},41.22,\n" for i, p in enumerate(images)), encoding="utf-8-sig")
    result = inspect_photos(images, tmp_path / "report", pos_csv=csv)
    assert result["gps"] == 0 and result["pos"] == 3
    assert result["suggested_srs"] is None
    assert detail(result)["route"]["flight_lines"] == 1


@pytest.mark.parametrize("bad", ["a.jpg,200,25,5", "a.jpg,40,NaN,5", "a.jpg,-81,23,inf",
                                  "other.jpg,1,1,1", "a.jpg,1,1,1\na.jpg,1,1,2"])
def test_reject_bad_pos(tmp_path, bad):
    csv = tmp_path/"pos.csv"
    csv.write_text("file,longitude,latitude,altitude\n"+bad, encoding="utf8")
    with pytest.raises(ValueError):
        read_pos(csv, {"a.jpg"})


def test_recommend_hardware_guard_and_known_zone():
    data = dict(errors=[], input_bytes=3*1024**3, median_megapixels=12, suggested_srs="EPSG:32617")
    normal = recommend(data, 30, 10, 25)
    unsafe = recommend(data, 1, 1, 15)
    assert normal["tile_size"] == 150 and normal["gate_passed"]
    assert not unsafe["gate_passed"] and {"DISK_RESERVE", "RAM_RESERVE"} <= set(unsafe["errors"])
    assert unsafe["tile_size"] < normal["tile_size"]
    assert not recommend(data, None, None, None)["gate_passed"]
    with pytest.raises(ValueError):
        recommend(data, float("nan"), None, 100)


def test_projected_vs_geographic_local_and_zone_edges():
    assert describe_crs("EPSG:4547")["metric_grid"]
    assert not describe_crs("EPSG:4490")["metric_grid"]
    assert not describe_crs("EPSG:4326")["metric_grid"]
    assert not describe_crs("EPSG:2263")["metric_grid"]  # US survey foot
    assert describe_crs("local")["kind"] == "local"
    assert suggested_utm([(-81, 42)]) == "EPSG:32617"
    assert suggested_utm([(151, -33)]) == "EPSG:32756"
    assert suggested_utm([(120.1, 41), (119.9, 41)]) is None
    assert suggested_utm([(0, 0)]) is None
    assert suggested_utm([(10, 85)]) is None
    with pytest.raises(ValueError):
        describe_crs("EPSG:999999")


def test_xy_transforms_no_vertical_fabrication():
    forward = transform_xy([[114., 30.]], "EPSG:4490", "EPSG:4547")
    assert forward["points"][0][0] == pytest.approx(500000, abs=.01)
    assert transform_xy(forward["points"], "EPSG:4547", "EPSG:4490")["points"][0] == pytest.approx([114., 30.])
    with pytest.raises(ValueError):
        transform_xy([[0, 1, 2]], "EPSG:4326", "EPSG:32617")
    with pytest.raises(ValueError):
        transform_xy([[40, 150]], "EPSG:4326", "EPSG:32617")
    with pytest.raises(ValueError):
        transform_xy([[114, 30]], "EPSG:4326", "EPSG:32617")


def test_metadata_origin_and_real_footprint(tmp_path):
    meta, photos = tmp_path/"metadata.xml", tmp_path/"photos.json"
    photos.write_text(json.dumps({"photos": [{"GPSLongitude": -81.70416203, "GPSLatitude": 41.22636719}]}))
    def verify(origin, target="EPSG:32617", centers=((30, -10, 3),)):
        meta.write_text(f"<ModelMetadata><SRS>EPSG:32617</SRS><SRSOrigin>{origin}</SRSOrigin></ModelMetadata>")
        return verify_coordinates(meta, photos, target, "440982,4564125,0", local_centers=centers)
    okay = verify("440982,4564125,0")
    assert okay["gate_passed"] and okay["roundtrip_max_m"] < 1e-6
    assert okay["absolute_accuracy"] == okay["vertical_reference"] == "unverified"
    assert not verify("440982,4564125,0", "EPSG:32618")["gate_passed"]
    assert not verify("440982,4564125,0", "local")["gate_passed"]
    assert not verify("440982,4564125,0", centers=[[800, 0]])["gate_passed"]
    assert not verify("440982,4564225,0")["gate_passed"]
    assert not verify("440982,4564125,NaN")["gate_passed"]
    assert not verify("440982,4564125,1")["gate_passed"]


def test_at_custom_components_and_missing_connectivity_report(tmp_path):
    report = tmp_path/"ATReport.xml"
    photos = "".join(f"<Photo><Id>{i}</Id><Filename>f{i}</Filename>"
                     "<Connections><NumberOfConnectedPhotos><AfterAT>1</AfterAT></NumberOfConnectedPhotos>"
                     "</Connections></Photo>" for i in range(4))
    report.write_text(f"<ATReport><Photos>{photos}</Photos><AutomaticTiePoints><AfterAT>"
                      "<NumberOfPoints>31</NumberOfPoints><RMSOfReprojectionErrors>1.6</RMSOfReprojectionErrors>"
                      "</AfterAT></AutomaticTiePoints></ATReport>")
    missing = inspect_at(report, tmp_path)
    assert missing["component_sizes"] is None and missing["lost_photos"] is None
    assert missing["sdk_components"] is None
    assert all(p["sdk_component"] is None for p in detail(missing)["photos"])
    assert "REVIEW_REPROJECTION" in missing["warnings"]
    acq = tmp_path/"acquisition_report"/"report.xml"
    acq.parent.mkdir()
    acq.write_text("<AcquisitionReport><PhotoComponents><Component><Id>0</Id><Id>1</Id></Component>"
                   "<Component><Id>2</Id><Id>3</Id></Component></PhotoComponents></AcquisitionReport>")
    result = inspect_at(report, tmp_path)
    assert result["component_sizes"] == [2, 2]
    assert "MULTIPLE_CONNECTED_COMPONENTS" in result["warnings"]
    acq.write_text(acq.read_text().replace("<Id>2", "<Id>1"))
    with pytest.raises(ValueError):
        inspect_at(report, tmp_path)


@pytest.fixture
def sdk_membership_example(tmp_path):
    # Two files share a name, order differs across the three sources and
    # component membership deliberately differs from graph connectivity.
    report = tmp_path / "ATReport.xml"
    photos = "".join(f"<Photo><Id>{i}</Id><Filename>same.jpg</Filename>"
                     "<Connections><NumberOfConnectedPhotos><AfterAT>2</AfterAT></NumberOfConnectedPhotos>"
                     "</Connections></Photo>" for i in (18, 2, 63, 40))
    report.write_text(f"<ATReport><Photos>{photos}</Photos><AutomaticTiePoints><AfterAT>"
                      "<NumberOfPoints>35</NumberOfPoints><RMSOfReprojectionErrors>0.4</RMSOfReprojectionErrors>"
                      "</AfterAT></AutomaticTiePoints></ATReport>")
    sdk = dict(by_photo_id={"2": 0, "40": 7, "18": 1, "63": 1}, main_component_photos=2,
               unassigned_photos=1, posed_main_component=1, source="synthetic")
    return report, sdk


def test_sdk_components_are_not_graph_or_poses(sdk_membership_example, tmp_path):
    report, sdk = sdk_membership_example
    missing = inspect_at(report, tmp_path, sdk_components=sdk)
    assert missing["main_component"] is missing["components"] is missing["lost_photos"] is None
    assert "COMPONENTS_UNAVAILABLE" in missing["warnings"]
    acq = tmp_path / "acquisition_report" / "report.xml"
    acq.parent.mkdir()
    acq.write_text("<AcquisitionReport><PhotoComponents><Component><Id>63</Id><Id>2</Id><Id>18</Id>"
                   "</Component><Component><Id>40</Id></Component></PhotoComponents>"
                   "<LostPhotos><Id>40</Id></LostPhotos></AcquisitionReport>")
    result = inspect_at(report, tmp_path, sdk_components=sdk)
    assert result["gate_passed"] and result["rms_px"] == 0.4
    assert (result["main_component"], result["components"], result["lost_photos"]) == (3, 2, 1)
    assert "SDK_COMPONENT_UNKNOWN" in result["warnings"]
    membership = result["sdk_components"]
    assert membership["source"] == "synthetic" and membership["matched_photos"] == 4
    assert membership["counts"] == {"0": 1, "1": 2, "7": 1}
    assert membership["main_component_photos"] == 2 and membership["posed_main_component"] == 1
    rows = detail(result)["photos"]
    assert [p["sdk_component"] for p in rows] == [1, 0, 1, 7]
    assert [p["component_index"] for p in rows] == [0, 0, 0, 1]
    assert "SDK_UNASSIGNED" in rows[1]["flags"] and "LOST" not in rows[1]["flags"]
    assert {"LOST", "SDK_COMPONENT_UNKNOWN"} <= set(rows[3]["flags"])


@pytest.mark.parametrize("changed", [
    {"by_photo_id": {"2": 0, "40": 7, "18": 1}},
    {"by_photo_id": {"2": 0, "40": 7, "18": 1, "99": 1}},
    {"by_photo_id": {"2": False, "40": 7, "18": 1, "63": 1}},
    {"main_component_photos": 3}, {"unassigned_photos": 2},
    {"posed_main_component": 3}, {"posed_main_component": -1},
])
def test_reject_misaligned_sdk_metadata(sdk_membership_example, tmp_path, changed):
    report, sdk = sdk_membership_example
    with pytest.raises(ValueError, match="SDK"):
        inspect_at(report, tmp_path, sdk_components={**sdk, **changed})
    assert not (tmp_path / "at.json").exists()


def test_at_rejects_dtd_and_empty_reports(tmp_path):
    report = tmp_path/"ATReport.xml"
    for value in ("<!DOCTYPE ATReport><ATReport/>", "<ATReport/>", "<Other/>"):
        report.write_text(value)
        with pytest.raises(ValueError):
            inspect_at(report, tmp_path)


def test_separate_control_and_check_residuals():
    base = dict(name="A", reference=[0, 0, 0], estimated=[3, 4, -2], check_point=False,
                category="full", srs="EPSG:32617")
    residuals = point_residuals([base, dict(base, name="B", estimated=[1, 0, 30], check_point=True, category="horizontal"),
                                dict(base, name="C", estimated=None), dict(base, name="D", srs="EPSG:4326")])
    control, check = residuals["groups"]
    assert control["xy_rmse_m"] == 5 and control["z_rmse_m"] == 2
    assert check["xy_rmse_m"] == 1 and check["z_rmse_m"] is None
    assert residuals["points"][2]["status"] == "not_estimated"
    assert residuals["points"][3]["status"] == "metric_projected_crs_required"


def test_gcp_same_planar_different_height_and_bad_pixels(tmp_path):
    images = write_synthetic(tmp_path)
    result = inspect_photos(images, tmp_path / "report")
    gcp = tmp_path/"gcp.txt"
    gcp.write_text("EPSG:2180\n340594 548098 70 12 19 photo_0.png\n340594 548098 70.5 13 27 photo_1.tif\n")
    audit = inspect_gcp_list(gcp, result["detail"], tmp_path)
    assert audit["distinct_xyz"] == 2 and audit["conflicting_xy"] == 1 and audit["eligible_for_review"] == 0
    gcp.write_text("WGS84 UTM 17N\n4 5 6 1000 1 photo_0.png")
    with pytest.raises(ValueError):
        inspect_gcp_list(gcp, result["detail"], tmp_path)
