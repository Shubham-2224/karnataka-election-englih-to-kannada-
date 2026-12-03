"""
Excel Generator - Create Excel files with extracted voter data
"""

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Border, Side, Alignment
from openpyxl.utils import get_column_letter
import os
from typing import List, Dict


def _serial_value(serial):
    """Serial number read from the PDF; a real number in Excel so the column sorts correctly."""
    serial = str(serial or '').strip()
    return int(serial) if serial.isdigit() else serial


def generate_excel(data: List[Dict], output_path: str) -> bool:
    """
    Generate Excel file from extracted data
    
    Args:
        data: Array of extracted voter data
        output_path: Path to save Excel file
    
    Returns:
        True if successful, raises exception on error
    """
    try:
        # Create workbook and worksheet
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = 'Voter Data'
        
        # Define base headers
        headers = [
            'Serial No', 
            'EPIC No', 
            'Name', 'Name (Kannada)',
            'Relative Name', 'Relative Name (Kannada)',
            'House No', 
            'Gender', 
            'Age', 
            'Booth Center', 'Booth Center (Kannada)',
            'Booth Address', 'Booth Address (Kannada)',
            'Part No', 'Booth No', 'Booth Name', 'Booth Name (Kannada)'
        ]

        # Apply styling to headers
        header_font = Font(bold=True, size=12, color='FFFFFFFF')
        header_fill = PatternFill(start_color='FF4472C4', end_color='FF4472C4', fill_type='solid')
        header_alignment = Alignment(horizontal='center', vertical='center')
  
        worksheet.append(headers) 
  
        # Style header row and set column widths
        for col_num in range(1, len(headers) + 1):
            cell = worksheet.cell(row=1, column=col_num)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment
            
            col_letter = get_column_letter(col_num)
            standard_widths = [10, 15, 28, 28, 28, 28, 22, 9, 7, 40, 40, 40, 40, 12, 12, 30, 30]
            worksheet.column_dimensions[col_letter].width = (
                standard_widths[col_num - 1] if col_num <= len(standard_widths) else 25)
        
        # Define border style
        thin_border = Border(
            left=Side(style='thin'),
            right=Side(style='thin'),
            top=Side(style='thin'),
            bottom=Side(style='thin')
        )
        
        # Sort data by Page, then Row, then Column (Perfect Spatial Row-wise Order)
        def get_spatial_key(rec):
            # Page, Row, Column (1-indexed based on dict)
            return (
                rec.get('page', 0), 
                rec.get('row', 0), 
                rec.get('column', 0)
            )

        data.sort(key=get_spatial_key)

        light_gray = PatternFill(start_color='FFF2F2F2', end_color='FFF2F2F2', fill_type='solid')
        top_aligned = Alignment(vertical='top')
        worksheet.freeze_panes = 'A2'

        # Add data rows
        for index, record in enumerate(data):
            row_num = index + 2
            
            # Prepare row values in order
            row_values = [
                _serial_value(record.get('serialNo')),   # serial number as printed in the roll
                record.get('voterID', ''),
                record.get('name', ''),
                record.get('nameKannada', ''),
                record.get('relativeName', ''),
                record.get('relativeNameKannada', ''),
                record.get('houseNo', ''),
                record.get('gender', ''),
                record.get('age', ''),
                record.get('boothCenter', ''),
                record.get('boothCenterKannada', ''),
                record.get('boothAddress', ''),
                record.get('boothAddressKannada', ''),
                record.get('prabhag', ''),
                record.get('boothNo', ''),
                record.get('boothName', ''),
                record.get('boothNameKannada', '')
            ]

            # Write row
            worksheet.append(row_values)
            
            # Style the row
            for col_num in range(1, len(headers) + 1):
                cell = worksheet.cell(row=row_num, column=col_num)
                cell.border = thin_border
                cell.alignment = top_aligned
                if index % 2 == 0:          # alternate row colours
                    cell.fill = light_gray
        
        # Save workbook
        workbook.save(output_path)
        print(f"Excel file generated: {output_path}")
        
        return True
    
    except Exception as e:
        print(f"Excel generation error: {str(e)}")
        raise

