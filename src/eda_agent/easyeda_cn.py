"""Run easyeda2kicad against the official EasyEDA CN (lceda.cn) endpoints."""

import sys

from easyeda2kicad import __main__ as easyeda_main
from easyeda2kicad.easyeda import easyeda_api

_CN_API_BASE_LEGACY = "https://lceda.cn"
_CN_API_ENDPOINT = "https://lceda.cn/api/products/{lcsc_id}/components"
_CN_ENDPOINT_SVG = "https://lceda.cn/api/products/{lcsc_id}/svgs"
_CN_ENDPOINT_3D_MODEL = "https://modules.lceda.cn/3dmodel/{uuid}"
_CN_ENDPOINT_3D_MODEL_STEP = "https://modules.lceda.cn/qAxj6KHrDKw4blvCG8QJPs7Y/{uuid}"
_CN_API_BASE_V2 = "https://pro.lceda.cn"


def main(argv: list[str] | None = None) -> int:
    previous = (
        easyeda_api.API_BASE_LEGACY,
        easyeda_api.API_ENDPOINT,
        easyeda_api.ENDPOINT_SVG,
        easyeda_api.ENDPOINT_3D_MODEL,
        easyeda_api.ENDPOINT_3D_MODEL_STEP,
        easyeda_api.API_BASE_V2,
        easyeda_api.EasyedaApi.__init__,
    )
    easyeda_api.API_BASE_LEGACY = _CN_API_BASE_LEGACY
    easyeda_api.API_ENDPOINT = _CN_API_ENDPOINT
    easyeda_api.ENDPOINT_SVG = _CN_ENDPOINT_SVG
    easyeda_api.ENDPOINT_3D_MODEL = _CN_ENDPOINT_3D_MODEL
    easyeda_api.ENDPOINT_3D_MODEL_STEP = _CN_ENDPOINT_3D_MODEL_STEP
    easyeda_api.API_BASE_V2 = _CN_API_BASE_V2
    original_init = previous[6]

    def init_cn(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.headers["Referer"] = "https://lceda.cn/"

    easyeda_api.EasyedaApi.__init__ = init_cn
    try:
        return easyeda_main.main(sys.argv[1:] if argv is None else argv)
    finally:
        (
            easyeda_api.API_BASE_LEGACY,
            easyeda_api.API_ENDPOINT,
            easyeda_api.ENDPOINT_SVG,
            easyeda_api.ENDPOINT_3D_MODEL,
            easyeda_api.ENDPOINT_3D_MODEL_STEP,
            easyeda_api.API_BASE_V2,
            easyeda_api.EasyedaApi.__init__,
        ) = previous


if __name__ == "__main__":
    sys.exit(main())
