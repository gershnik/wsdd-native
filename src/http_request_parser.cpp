
// Copyright (c) 2022, Eugene Gershnik
// Copyright (c) 2003-2022 Christopher M. Kohlhoff (chris at kohlhoff dot com)
// SPDX-License-Identifier: BSD-3-Clause

#include "http_request_parser.h"

void HttpRequestParser::reset() {
    m_state = method_start;
    m_accumulator1.clear();
    m_accumulator2.clear();
    m_totalHeadersSize = 0;
}

auto HttpRequestParser::consume(HttpRequest & req, uint8_t input) -> ResultType {
    switch (m_state) {
    case method_start:
        if (!isChar(input) || isCtl(input) || isTSpecial(input))
            return Bad;
        
        m_accumulator1 += input;
        m_state = method;
        return Indeterminate;
    
    case method:
        if (input == u8' ') {
            req.method = m_accumulator1;
            m_accumulator1.clear();
            m_state = uri;
            return Indeterminate;
        }
        if (!isChar(input) || isCtl(input) || isTSpecial(input))
            return Bad;
    
        if (m_accumulator1.size() == s_maxMethodSize)
            return Bad;
        m_accumulator1 += input;
        return Indeterminate;
    
    case uri:
        if (input == u8' ') {
            if (m_accumulator1.empty())
                return Bad;

            req.uri = m_accumulator1;
            m_accumulator1.clear();
            m_state = http_version_h;
            return Indeterminate;
        }
        if (isCtl(input))
            return Bad;
      
        if (m_accumulator1.size() == s_maxUriSize)
            return Bad;
        m_accumulator1 += input;
        return Indeterminate;
  
    case http_version_h:
        if (input == u8'H') {
            m_state = http_version_t_1;
            return Indeterminate;
        }
        return Bad;

    case http_version_t_1:
        if (input == u8'T') {
            m_state = http_version_t_2;
            return Indeterminate;
        }
        return Bad;
    
    case http_version_t_2:
        if (input == u8'T') {
            m_state = http_version_p;
            return Indeterminate;
        }
        return Bad;
    
    case http_version_p:
        if (input == u8'P') {
            m_state = http_version_slash;
            return Indeterminate;
        }
        return Bad;
    
    case http_version_slash:
        if (input == u8'/') {
            m_state = http_version_major;
            return Indeterminate;
        }
        return Bad;
    
    case http_version_major:
        if (isDigit(input)) {
            unsigned digit = input - '0';
            if (digit != 1)
                return Bad;
            req.versionMajor = digit; 
            m_state = http_version_dot;
            return Indeterminate;
        }
        return Bad;
  
    case http_version_dot:
        if (input == u8'.') {
            m_state = http_version_minor;
            return Indeterminate;
        }
        return Bad;
    
    case http_version_minor:
        if (isDigit(input)) {
            unsigned digit = input - '0';
            if (digit != 0 && digit != 1)
                return Bad;
            req.versionMinor = digit;
            m_state = expecting_method_end_cr;
            return Indeterminate;
        }
        return Bad;
    
    case expecting_method_end_cr:
        if (input == u8'\r') {
            m_state = expecting_method_end_lf;
            return Indeterminate;
        }
        return Bad;

    case expecting_method_end_lf:
        if (input == u8'\n') {
            m_state = header_line_start;
            return Indeterminate;
        }
        return Bad;
    
    case header_line_start:
        if (input == u8'\r') {
            m_state = expecting_end_lf;
            return Indeterminate;
        }
        if (!isChar(input) || isCtl(input) || isTSpecial(input))
            return Bad;
    
        if (m_totalHeadersSize == s_maxHeadersSize)
            return Bad;
        m_accumulator1 += input;
        ++m_totalHeadersSize;
        m_state = header_name;
        return Indeterminate;
    
    case header_name:
        if (input == u8':') {

            m_state = space_before_header_value;
            return Indeterminate;
        }
        if (!isChar(input) || isCtl(input) || isTSpecial(input))
            return Bad;

        if (m_totalHeadersSize == s_maxHeadersSize)
            return Bad;
        m_accumulator1 += input;
        ++m_totalHeadersSize;
        return Indeterminate;
    
    case space_before_header_value:
        if (input == u8' ' || input == u8'\t') {
            return Indeterminate;
        }
        if (input == u8'\r') {
            m_state = expecting_line_end_lf;
            return Indeterminate;
        }
        if (isCtl(input))
            return Bad;

        if (m_totalHeadersSize == s_maxHeadersSize)
            return Bad;
        m_accumulator2 += input;
        ++m_totalHeadersSize;
        m_state = header_value;
        return Indeterminate;
    
    case header_value:
        if (input == u8'\r') {
            m_state = expecting_line_end_lf;
            return Indeterminate;
        }
        if (input != u8'\t' && isCtl(input))
            return Bad;
    
        if (m_totalHeadersSize == s_maxHeadersSize)
            return Bad;
        m_accumulator2 += input;
        ++m_totalHeadersSize;
        return Indeterminate;
    
    case expecting_line_end_lf:
        if (input == u8'\n') {
            size_t trimmedSize = 0;
            for (trimmedSize = m_accumulator2.size(); trimmedSize != 0; --trimmedSize) {
                if (char c = m_accumulator2[trimmedSize - 1]; c != u8' ' && c != u8'\t')
                    break;
            }
            m_accumulator2.resize(trimmedSize);
            if (!req.addHeader(m_accumulator1, m_accumulator2))
                return Bad;
            
            m_accumulator1.clear();
            m_accumulator2.clear();
            m_state = header_line_start;
            return Indeterminate;
        }
        return Bad;
    
    case expecting_end_lf:
        return (input == u8'\n') ? Good : Bad;
  
    }

    return Bad;
}


