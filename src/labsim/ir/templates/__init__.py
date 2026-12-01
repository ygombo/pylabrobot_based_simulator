"""Registry of protocol templates."""

from typing import Dict

from labsim.ir.templates import absorbance, fluorescence
from labsim.ir.templates.base import Generated, ParameterSpec, ProtocolTemplate, regenerate

PROTOCOL_TEMPLATES: Dict[str, ProtocolTemplate] = {
  t.id: t for t in (absorbance.TEMPLATE, fluorescence.TEMPLATE)
}

__all__ = ["Generated", "PROTOCOL_TEMPLATES", "ParameterSpec", "ProtocolTemplate", "regenerate"]
