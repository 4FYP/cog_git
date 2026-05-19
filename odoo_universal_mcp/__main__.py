"""Allows: python -m odoo_universal_mcp"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from odoo_universal_mcp.server import main
main()
