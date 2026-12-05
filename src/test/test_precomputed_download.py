"""precomputed.zip is read from the in_register_with edge (image_precomputed)
and surfaced in ChannelImage.get_url, with no network existence check."""
import unittest

from vfbquery.term_info_queries import (
    ChannelImage, Image, MinimalEntityInfo, TemplateChannel,
)


def _entity(short_form):
    return MinimalEntityInfo(
        short_form=short_form, iri="http://example.org/" + short_form,
        label=short_form, types=["Individual"], unique_facets=[], symbol="",
    )


def _channel_image(precomputed):
    folder = "http://www.virtualflybrain.org/data/VFB/i/0010/1567/VFB_00101567/"
    image = Image(
        index=[], template_channel=_entity("VFBc_1"), template_anatomy=_entity("VFB_1"),
        image_folder=folder, image_nrrd=folder + "volume.nrrd",
        image_precomputed=precomputed,
    )
    return ChannelImage(image=image, channel=_entity("VFBc_2"), imaging_technique=_entity("FBbi_1"))


class PrecomputedDownloadTest(unittest.TestCase):
    def test_url_returned_over_https(self):
        ci = _channel_image("http://www.virtualflybrain.org/data/VFB/i/0010/1567/VFB_00101567/precomputed.zip")
        self.assertEqual(
            ci.get_url("", "precomputed.zip"),
            "https://www.virtualflybrain.org/data/VFB/i/0010/1567/VFB_00101567/precomputed.zip",
        )

    def test_missing_property_gives_empty_string(self):
        self.assertEqual(_channel_image("").get_url("", "precomputed.zip"), "")

    def test_defaults_to_empty_on_template_channel(self):
        tc = TemplateChannel(index=[], channel=_entity("VFBc_1"))
        self.assertEqual(tc.image_precomputed, "")


if __name__ == "__main__":
    unittest.main()
