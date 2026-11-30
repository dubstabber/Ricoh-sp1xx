package sp1xx.app

import android.content.Context

object PrinterText {
    fun of(context: Context, text: String): String {
        val id = when (text) {
            "Service call SC560" -> R.string.printer_service_sc560
            "Service call SC587" -> R.string.printer_service_sc587
            "Service call SC670" -> R.string.printer_service_sc670
            "Service call SC828" -> R.string.printer_service_sc828
            "Service call SC871" -> R.string.printer_service_sc871
            "Service call SC650" -> R.string.printer_service_sc650
            "Service call SC101" -> R.string.printer_service_sc101
            "Service call SC669" -> R.string.printer_service_sc669
            "Service call SC688" -> R.string.printer_service_sc688
            "Service call SC559" -> R.string.printer_service_sc559
            "Service call SC545" -> R.string.printer_service_sc545
            "Service call SC544" -> R.string.printer_service_sc544
            "Service call SC543" -> R.string.printer_service_sc543
            "Service call SC542" -> R.string.printer_service_sc542
            "Service call SC541" -> R.string.printer_service_sc541
            "Service call SC500" -> R.string.printer_service_sc500
            "Service call SC491" -> R.string.printer_service_sc491
            "Service call SC220" -> R.string.printer_service_sc220
            "Service call SC204" -> R.string.printer_service_sc204
            "Service call SC203" -> R.string.printer_service_sc203
            "Service call SC202" -> R.string.printer_service_sc202
            "Zoom (use Zoom setting)" -> R.string.printer_zoom_choice
            "300 sec" -> R.string.printer_three_hundred_sec
            "60 sec" -> R.string.printer_sixty_sec
            "15 sec" -> R.string.printer_fifteen_sec
            "30 sec" -> R.string.printer_thirty_sec
            "10 sec" -> R.string.printer_ten_sec
            "0 sec" -> R.string.printer_zero_sec
            "Off" -> R.string.printer_off_choice
            "inch" -> R.string.printer_inch_unit
            "Recycled" -> R.string.printer_recycled_paper
            "Thick" -> R.string.printer_thick_paper
            "Plain" -> R.string.printer_plain_paper
            "Thin" -> R.string.printer_thin_paper
            "Custom paper size" -> R.string.printer_custom_paper_size
            "Up to 20 characters." -> R.string.printer_twenty_chars
            "25-400 %, used when Reduce / Enlarge is set to Zoom." -> R.string.printer_copy_zoom_help
            "How long the printer waits for the rest of a job." -> R.string.printer_io_timeout_help
            "Continue automatically after a paper size/type mismatch." -> R.string.printer_auto_continue_help
            "Accept Letter for A4 jobs and vice versa." -> R.string.printer_sub_paper_help
            "Keep the same USB identity on every computer." -> R.string.printer_fixed_usb_help
            "Printer-side density adjustment, -3 (light) .. +3 (dark)." -> R.string.printer_image_density_help
            "Improves printing in dry conditions." -> R.string.printer_low_humidity_help
            "Shifts the print position (-6..+6); print a test sheet to check." -> R.string.printer_registration_help
            "148-356 mm, or 583-1402 (5.83-14.02 in) when the unit is inch." -> R.string.printer_custom_length_help
            "90-216 mm, or 354-850 (3.54-8.50 in) when the unit is inch." -> R.string.printer_custom_width_help
            "Type of the paper loaded in the tray." -> R.string.printer_paper_type_help
            "Size of the paper loaded in the tray." -> R.string.printer_paper_size_help
            "Own fax number" -> R.string.printer_own_fax_number
            "Own name" -> R.string.printer_own_name
            "Zoom" -> R.string.printer_zoom
            "Reduce / Enlarge" -> R.string.printer_reduce_enlarge
            "Toner Save (copies)" -> R.string.printer_toner_save_copies
            "I/O Time Out" -> R.string.printer_io_timeout_setting
            "Auto Continue" -> R.string.printer_auto_continue
            "Sub Paper Size" -> R.string.printer_sub_paper_size
            "Fixed USB Port" -> R.string.printer_fixed_usb_port
            "Image density" -> R.string.printer_image_density
            "Low Humidity Mode" -> R.string.printer_low_humidity_mode
            "Energy Saver Mode 2 timer" -> R.string.printer_energy_saver_timer
            "Registration: vertical" -> R.string.printer_registration_vertical
            "Registration: horizontal" -> R.string.printer_registration_horizontal
            "Custom size length" -> R.string.printer_custom_size_length
            "Custom size width" -> R.string.printer_custom_size_width
            "Custom size unit" -> R.string.printer_custom_size_unit
            "Paper type" -> R.string.printer_paper_type
            "Paper size" -> R.string.printer_paper_size
            "Fax" -> R.string.printer_fax_counter
            "Copy" -> R.string.printer_copy_group
            "Printer" -> R.string.printer_printer_counter
            "System" -> R.string.printer_system_group
            "Paper" -> R.string.printer_paper_group
            "Unknown" -> R.string.printer_job_unknown
            "Processing" -> R.string.printer_job_processing
            "Error" -> R.string.printer_job_error
            "Cancelled" -> R.string.printer_job_cancelled
            "Completed" -> R.string.printer_job_completed
            "Total" -> R.string.printer_total
            "Jam total" -> R.string.printer_jam_total
            "Fax reception" -> R.string.printer_fax_reception
            "Fax transmission" -> R.string.printer_fax_transmission
            "Scanner: black" -> R.string.printer_scanner_black
            "Scanner: full colour" -> R.string.printer_scanner_full_colour
            "Scanner" -> R.string.printer_scanner_counter
            "Copier" -> R.string.printer_copier_counter
            "ADF jam" -> R.string.printer_adf_jam
            "ADF scan" -> R.string.printer_adf_scan
            "Scan: black" -> R.string.printer_scan_black
            "Scan: full colour" -> R.string.printer_scan_full_colour
            "Scan total" -> R.string.printer_scan_total
            "Print total" -> R.string.printer_print_total
            "unknown" -> R.string.printer_unknown_lower
            "Other" -> R.string.printer_other
            "Taiwan" -> R.string.printer_taiwan
            "China" -> R.string.printer_china
            "Destination" -> R.string.printer_destination
            "Engine firmware" -> R.string.printer_engine_firmware
            "Controller firmware" -> R.string.printer_controller_firmware
            "Serial number" -> R.string.printer_serial_number
            "Model" -> R.string.printer_model
            "Vendor" -> R.string.printer_vendor
            "Check that the printer is switched on and the USB cable is connected." -> R.string.printer_printer_not_responding_detail
            "The printer reports a fault. Switch it off and on again; if the error comes back, contact service." -> R.string.printer_service_detail
            "The printer ran out of memory and cancelled the job." -> R.string.printer_out_of_memory_cancelled
            "Printing continues in a while." -> R.string.printer_printing_continues
            "I/O timeout." -> R.string.printer_io_timeout
            "Change the paper size." -> R.string.printer_change_paper_size
            "Open the indicated cover." -> R.string.printer_open_indicated_cover
            "Front sides are printed. Take out all printed sheets in the order they came out (the last one too), turn the stack over like a page of a book so the blank sides face up, and put it back in the paper tray with the edge that came out first going in first, with no other paper in the tray. Then press Start." -> R.string.printer_duplex_detail
            "Open the indicated cover and check that the print cartridge is installed correctly." -> R.string.printer_check_cartridge
            "Open the indicated cover and replace the print cartridge." -> R.string.printer_replace_cartridge_cover
            "Prepare a new print cartridge." -> R.string.printer_prepare_cartridge
            "Close the indicated cover." -> R.string.printer_close_indicated_cover
            "Open the indicated cover and remove the paper." -> R.string.printer_adf_remove_paper
            "Load paper if the tray is empty. For a misfeed, check the paper tray, open the indicated cover and remove any jammed paper, then press Start." -> R.string.printer_paper_misfeed_detail
            "Load paper of the correct size, then press Start." -> R.string.printer_correct_paper_size
            "Press Stop (Job Reset) to cancel the job or Start to continue printing." -> R.string.printer_stop_start_detail
            "Update the engine firmware again." -> R.string.printer_update_engine_again
            "Update the controller firmware again." -> R.string.printer_update_controller_again
            "Switch the printer off and on again." -> R.string.printer_switch_off_on
            "Do not switch the printer off." -> R.string.printer_do_not_switch_off
            "Standing by in energy saver mode." -> R.string.printer_standing_by
            "Almost empty" -> R.string.printer_almost_empty
            "Empty" -> R.string.printer_empty
            "Unknown printer status" -> R.string.printer_unknown_printer_status
            "Status unavailable" -> R.string.printer_status_unavailable
            "Printer not responding" -> R.string.printer_printer_not_responding
            "Memory full" -> R.string.printer_memory_full
            "Memory overflow" -> R.string.printer_memory_overflow
            "Engine cooling down" -> R.string.printer_engine_cooling
            "Scanner disconnected" -> R.string.printer_scanner_disconnected
            "Printing cancelled" -> R.string.printer_printing_cancelled
            "Fax reception memory overflow" -> R.string.printer_fax_reception_memory_overflow
            "Fax memory overflow" -> R.string.printer_fax_memory_overflow
            "Fax: reception error" -> R.string.printer_fax_reception_error
            "Fax: transmission error" -> R.string.printer_fax_transmission_error
            "Fax: dial failed" -> R.string.printer_fax_dial_failed
            "Fax: failed to connect" -> R.string.printer_fax_connect_failed
            "Cannot print report" -> R.string.printer_cannot_print_report
            "Cannot print fax" -> R.string.printer_cannot_print_fax
            "Open the front cover" -> R.string.printer_open_front_cover
            "Turn the paper over" -> R.string.printer_turn_paper_over
            "Print cartridge not detected" -> R.string.printer_cartridge_not_detected
            "Out of toner" -> R.string.printer_out_of_toner
            "Toner almost empty" -> R.string.printer_toner_almost_empty
            "Cover open" -> R.string.printer_cover_open
            "Misfeed in the ADF" -> R.string.printer_misfeed_adf
            "Paper type mismatch" -> R.string.printer_paper_type_mismatch
            "Out of paper / misfeed" -> R.string.printer_out_of_paper_misfeed
            "Paper size error" -> R.string.printer_paper_size_error
            "Paper size mismatch" -> R.string.printer_paper_size_mismatch
            "Engine firmware update failed" -> R.string.printer_engine_fw_update_failed
            "Engine firmware updated" -> R.string.printer_engine_fw_updated
            "Updating engine firmware..." -> R.string.printer_updating_engine_fw
            "Downloading engine firmware..." -> R.string.printer_downloading_engine_fw
            "Controller firmware update failed" -> R.string.printer_controller_fw_update_failed
            "Controller firmware updated" -> R.string.printer_controller_fw_updated
            "Updating controller firmware..." -> R.string.printer_updating_controller_fw
            "Downloading controller firmware..." -> R.string.printer_downloading_controller_fw
            "Waiting to redial..." -> R.string.printer_waiting_redial
            "Copying..." -> R.string.printer_copying
            "Initializing..." -> R.string.printer_initializing
            "Receiving fax..." -> R.string.printer_receiving_fax
            "Telephone in use" -> R.string.printer_telephone_in_use
            "On hook" -> R.string.printer_on_hook
            "Dialing..." -> R.string.printer_dialing
            "Scanning..." -> R.string.printer_scanning_busy
            "Transmitting fax..." -> R.string.printer_transmitting_fax
            "Printing fax..." -> R.string.printer_printing_fax
            "Printing report..." -> R.string.printer_printing_report
            "Printing..." -> R.string.printer_printing_busy
            "Cancelling job..." -> R.string.printer_cancelling_job
            "Warming up..." -> R.string.printer_warming_up
            "Energy Saver Mode 2" -> R.string.printer_energy_saver_2
            "Energy Saver Mode 1" -> R.string.printer_energy_saver_1
            "Ready" -> R.string.printer_ready
            "mm or 1/100 in" -> R.string.printer_custom_size_unit_range
            "Toner level unavailable" -> R.string.printer_toner_level_unavailable
            "Toner level unknown" -> R.string.printer_toner_level_unknown
            "Sending data to printer." -> R.string.printer_sending_data_to_printer
            else -> return text
        }
        return context.getString(id)
    }
}
